"""Coordinated IFC4 BIM model generator for data hall `hall_seed000_d000`.

Rebuilds the architectural/MEP background exactly from the seven-sheet drawing set
(A-101, A-301, A-601, A-602, E-101, M-101, F-101) with all geometry baked as
literals, then routes the three services (Telecom Cable Tray CT-1, Power Busway
BUS-1, Chilled Water CHW-1) clash-free, connected, code-compliant, and near
minimum length.

Usage:
    python3 output/solution.py [OUT_IFC_PATH]
"""

from __future__ import annotations

import json
import math
import os
import sys
import uuid
from pathlib import Path

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.guid
import numpy as np

# ---------------------------------------------------------------------------
# Deterministic GUID helper (reproducible across runs)
# ---------------------------------------------------------------------------
_GUID_NS = uuid.UUID("7f3b5c10-9a4e-4b2c-8d11-00000000d000")


def det_guid(key: str) -> str:
    return ifcopenshell.guid.compress(uuid.uuid5(_GUID_NS, key).hex)


# ---------------------------------------------------------------------------
# Drawing-extracted literal constants (all dimensions in millimetres)
# ---------------------------------------------------------------------------
HALL_LENGTH_X = 27000.0  # West-to-East internal dimension (A-101: 45 x 600 tiles)
HALL_WIDTH_Y = 21000.0   # South-to-North internal dimension (A-101: 35 x 600 tiles)
TILE_PITCH = 600.0       # Access-floor tile grid pitch (A-101 Note 3, A-602)

# Vertical datums relative to Finished Floor = 0.0 (A-301, A-602)
Z_FINISHED_FLOOR = 0.0
ACCESS_FLOOR_THK = 35.0               # Top at 0.0, underside at -35.0
Z_ACCESS_FLOOR_BOT = -ACCESS_FLOOR_THK
Z_STRUCTURAL_SLAB = -900.0            # Plenum clear depth = 865 mm (-900..-35)
Z_CEILING_SOFFIT = 3600.0             # Underside of structure; column top
Z_MIN_CLEAR_HEIGHT = 2600.0           # ANSI/TIA-942 minimum clear height
Z_CEILING_DEFLECTOR = 3575.0          # 25 mm below ceiling soffit (A-301, A-602)
SPRINKLER_STANDOFF = 460.0            # Clear below every deflector (A-602, F-101)
Z_OVERHEAD_MAX = Z_CEILING_DEFLECTOR - SPRINKLER_STANDOFF  # 3115.0 mm
UNDERFLOOR_TRAY_CLEAR = 20.0          # ANSI/TIA-942-B 8.6.2 below -35 panel (A-301)

# Structural columns: 600 x 600, FF (0) to soffit (+3600) on 8400 x 8400 grid
COLUMN_SIZE = 600.0
COLUMN_HEIGHT = 3600.0
STRUCTURAL_COLUMNS = [
    ("COL-A1", "A-1", 8400.0, 8400.0),
    ("COL-B1", "B-1", 16800.0, 8400.0),
    ("COL-C1", "C-1", 25200.0, 8400.0),
    ("COL-A2", "A-2", 8400.0, 16800.0),
    ("COL-B2", "B-2", 16800.0, 16800.0),
    ("COL-C2", "C-2", 25200.0, 16800.0),
]

# Cabinet dimensions (A-601, A-602)
CAB_WIDTH_C1 = 600.0
CAB_WIDTH_N1 = 800.0
CAB_DEPTH = 1200.0
CAB_HEIGHT = 2000.0
CAB_RU = 42
CAB_POWER_KW = 8.0

# Row definitions from A-101 & A-601
# Cross-aisle east edge is common to every row at x = 11400 mm (A-101 Note 5).
ROW_WEST_X = 1800.0
CROSS_AISLE_EAST_X = 11400.0

# Token meanings in bay sequence:
#   "C1"  : 600 mm server cabinet
#   "N1"  : 800 mm distributor cabinet
#   "CU"  : 600 mm in-row CRAH unit
#   "SP"  : 600 mm spare position (empty, not in contract)
#   "-600": 600 mm omitted bay for structural column
#   "CA"  : cross aisle (advances cursor to CROSS_AISLE_EAST_X = 11400.0)
ROW_SPECS = [
    {
        "row": "A",
        "y_center": 3000.0,
        "facing": "SOUTH",
        "seq": (
            ["C1"] * 4 + ["CU"] + ["C1"] * 3 + ["N1"] + ["C1"] * 3 + ["CU"]
            + ["CA"]
            + ["C1"] * 6 + ["SP"] + ["CU"] + ["C1"] * 5
        ),
    },
    {
        "row": "B",
        "y_center": 6000.0,
        "facing": "NORTH",
        "seq": (
            ["C1"] * 4 + ["CU"] + ["C1"] * 5 + ["N1"] * 2 + ["CU"]
            + ["CA"]
            + ["C1"] * 7 + ["SP"] + ["CU"] + ["C1"] * 5
        ),
    },
    {
        "row": "C",
        "y_center": 8400.0,
        "facing": "SOUTH",
        "seq": (
            ["C1"] * 3 + ["CU"] + ["C1"] * 6 + ["-600"] * 2 + ["CU"]
            + ["CA"]
            + ["N1"] + ["C1"] * 4 + ["CU"] + ["SP"] + ["C1"] + ["-600"] * 2 + ["C1"] * 3
        ),
    },
    {
        "row": "D",
        "y_center": 11400.0,
        "facing": "NORTH",
        "seq": (
            ["C1"] * 4 + ["CU"] + ["C1"] * 3 + ["N1"] * 2 + ["C1"] * 2 + ["CU"]
            + ["CA"]
            + ["C1"] * 7 + ["SP"] + ["CU"] + ["C1"] * 5
        ),
    },
    {
        "row": "E",
        "y_center": 13800.0,
        "facing": "SOUTH",
        "seq": (
            ["C1"] * 4 + ["CU"] + ["C1"] * 5 + ["N1"] + ["C1"] + ["CU"]
            + ["CA"]
            + ["C1"] * 6 + ["SP"] + ["CU"] + ["C1"] * 5
        ),
    },
    {
        "row": "F",
        "y_center": 16800.0,
        "facing": "NORTH",
        "seq": (
            ["C1"] * 4 + ["CU"] + ["C1"] * 5 + ["-600"] * 2 + ["CU"]
            + ["CA"]
            + ["N1"] * 2 + ["C1"] * 5 + ["SP"] + ["-600"] + ["CU"] + ["C1"] * 4
        ),
    },
]

# Perimeter CRAHs (A-601, A-101, M-101): 1200 x 900 x 2000, facing NORTH
PERIM_CRAH_W = 1200.0
PERIM_CRAH_D = 900.0
PERIM_CRAH_H = 2000.0
PERIMETER_CRAHS = [
    ("CRAH-01", "B01", 600.0, 0.0),
    ("CRAH-02", "P01", 9000.0, 0.0),
    ("CRAH-03", "AC01", 16800.0, 0.0),
    ("CRAH-04", "AQ01", 25200.0, 0.0),
]

# In-row CRAH dimensions (A-601)
INROW_CRAH_W = 600.0
INROW_CRAH_D = 1200.0
INROW_CRAH_H = 2000.0

# PDUs (A-601, A-101 Note 8, E-101): 762 x 813 x 1959, front flush with row front
PDU_W = 762.0
PDU_D = 813.0
PDU_H = 1959.0
PDU_SPECS = [
    # (tag, serves_row, tile, x_west, y_south, facing)
    ("PDU-01", "A", "AJ05", 21000.0, 2400.0, "SOUTH"),
    ("PDU-02", "B", "AK10", 21600.0, 6600.0 - PDU_D, "NORTH"),
    ("PDU-03", "C", "AJ14", 21200.0, 7800.0, "SOUTH"),
    ("PDU-04", "D", "AK19", 21600.0, 12000.0 - PDU_D, "NORTH"),
    ("PDU-05", "E", "AJ23", 21000.0, 13200.0, "SOUTH"),
    ("PDU-06", "F", "AK28", 22000.0, 17400.0 - PDU_D, "NORTH"),
]

# Cold-Aisle Containment (A-602, A-101 Detail 2, A-301 Detail 3)
CAC_ROOF_WIDTH = 1400.0
CAC_ROOF_THK = 55.5
CAC_ROOF_UNDERSIDE = 2000.0
CAC_DOOR_THK = 60.0
CAC_DOOR_HEIGHT = 2055.5  # Flush with roof top (2000 + 55.5)
CAC_ROOF_X_SPANS = [
    ("W", 1800.0, 10200.0),
    ("E", 11400.0, 19800.0),
]
# Four end doors per aisle: immediately outside each roof panel end (zero clash)
CAC_DOOR_X_SPANS = [
    ("1", 1740.0, 1800.0),
    ("2", 10200.0, 10260.0),
    ("3", 11340.0, 11400.0),
    ("4", 19800.0, 19860.0),
]
CAC_AISLES = [
    ("CAC-BC", "ROWS B / C", 7200.0),
    ("CAC-DE", "ROWS D / E", 12600.0),
]

# Sprinklers (F-101, A-301): 63 ceiling heads + 16 in-aisle heads = 79 total
SPRINKLER_RADIUS = 25.0  # 50 mm diameter deflector/body
CEILING_SPR_XS = [1500.0 + 3000.0 * i for i in range(9)]  # 1500..25500
CEILING_SPR_YS = [1500.0 + 3000.0 * j for j in range(7)]  # 1500..19500
# Two ceiling heads relocated 60 mm clear of columns COL-B2 and COL-C2 per F-101
CEILING_SPR_RELOCATIONS = {
    (16500.0, 16500.0): (16440.0, 16500.0),
    (25500.0, 16500.0): (25500.0, 16440.0),
}
INAISLE_SPR_DEFLECTOR_Z = 1890.0  # 110 mm below containment roof underside 2000 (A-301 Detail 3)
INAISLE_SPR_XS = [
    2300.0, 2300.0 + 7400.0 / 3.0, 2300.0 + 2.0 * 7400.0 / 3.0, 9700.0,
    11900.0, 11900.0 + 7400.0 / 3.0, 11900.0 + 2.0 * 7400.0 / 3.0, 19300.0,
]

# Service Entry Coordinates (E-101, M-101)
SERVICE_ENTRY_X = 0.0
SERVICE_ENTRY_Y = 9900.0

# Pathway Cross-Sections & Coordinated Tier Elevations (A-602, E-101, M-101, A-301)
# Tier 1 (Under-Floor Plenum): Telecom Cable Tray CT-1
TRAY_W = 683.0
TRAY_H = 127.0
TRAY_Z_CENTER = -150.0  # Z in [-213.5, -86.5]: 51.5 mm below -35 panel (>= 20 mm TIA-942-B)

# Tier 2 (Overhead Lower): Chilled Water Pipe CHW-1
# DN100 bare OD 114.3 mm + 25.4 mm min insulation -> ASTM C585 jacket OD 168.3 mm (M-101 Note 4)
CHW_BARE_OD = 114.3
CHW_INS_MIN = 25.4
CHW_JACKET_OD = 168.3
CHW_JACKET_R = CHW_JACKET_OD / 2.0  # 84.15 mm
CHW_Z_CENTER = 2740.0   # Z in [2655.85, 2824.15]: +55.85 above 2600, +30.45 even with extra +25.4

# Tier 3 (Overhead Upper): Power Busway BUS-1
BUS_W = 128.0
BUS_H = 147.0
BUS_Z_CENTER = 2990.0   # Z in [2916.5, 3063.5]: 511.5 mm below 3575 deflectors (>= 460 mm)
BUS_MAX_SUPPORT_SPACING = 1500.0  # NFPA 70 Art. 368 (E-101 Note 4, A-602)

# Coordinated Spine & Hot-Aisle Header Coordinates
# Trunks sit strictly inside the west service strip X in [0, 1800] (A-101 Keyed Note 2)
# so every E-W header starts <= 1800 mm and continuously spans all rows from their west end.
TRUNK_X_TRAY = 1400.0   # X in [1058.5, 1741.5] -> E-W headers start at 1741.5 < 1800
TRUNK_X_BUS = 1700.0    # X in [1636.0, 1764.0] -> E-W headers start at 1764.0 < 1800
TRUNK_X_CHW = 1700.0    # X in [1615.85, 1784.15] -> E-W headers start at 1784.15 < 1800
HOT_AISLE_AB_Y = 4500.0
HOT_AISLE_CD_Y = 9900.0
HOT_AISLE_EF_Y = 15300.0
PERIM_GALLERY_Y = 1500.0

HEADER_END_X_AB = 17800.0
HEADER_END_X_CD = 17800.0
HEADER_END_X_EF = 18200.0
PERIM_END_X = 24800.0


# ---------------------------------------------------------------------------
# Coordinate / Tile Helpers
# ---------------------------------------------------------------------------
def col_index_to_letters(idx: int) -> str:
    """0 -> 'A', 25 -> 'Z', 26 -> 'AA', ..."""
    letters = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def tile_address(x_west: float, y_south: float) -> str:
    col = int(math.floor((x_west + 1e-6) / TILE_PITCH))
    row = int(math.floor((y_south + 1e-6) / TILE_PITCH)) + 1
    return f"{col_index_to_letters(col)}{row:02d}"


def facing_to_rz(facing: str) -> float:
    """Rotation about Z about footprint center; local +Y = front face."""
    if facing == "NORTH":
        return 0.0
    if facing == "SOUTH":
        return math.pi
    if facing == "EAST":
        return -math.pi / 2.0
    if facing == "WEST":
        return math.pi / 2.0
    raise ValueError(f"Unknown facing: {facing}")


def placement_matrix_m(cx_mm: float, cy_mm: float, z0_mm: float, rz_rad: float = 0.0) -> np.ndarray:
    """4x4 homogeneous transform with translations in METRES (per ifcopenshell API)."""
    c = math.cos(rz_rad)
    s = math.sin(rz_rad)
    return np.array(
        [
            [c, -s, 0.0, cx_mm / 1000.0],
            [s, c, 0.0, cy_mm / 1000.0],
            [0.0, 0.0, 1.0, z0_mm / 1000.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=float,
    )


# ---------------------------------------------------------------------------
# Geometry Builders (strictly 2D profile points for IFC4 EXPRESS compliance)
# ---------------------------------------------------------------------------
def make_rect_solid(f: ifcopenshell.file, body_ctx, x_dim: float, y_dim: float, z_height: float):
    """Axis-aligned box centered at local (0, 0) in XY, extruded 0..z_height in +Z."""
    pos2d = f.createIfcAxis2Placement2D(f.createIfcCartesianPoint((0.0, 0.0)), None)
    profile = f.createIfcRectangleProfileDef("AREA", None, pos2d, float(x_dim), float(y_dim))
    pos3d = f.createIfcAxis2Placement3D(f.createIfcCartesianPoint((0.0, 0.0, 0.0)), None, None)
    zdir = f.createIfcDirection((0.0, 0.0, 1.0))
    solid = f.createIfcExtrudedAreaSolid(profile, pos3d, zdir, float(z_height))
    return f.createIfcShapeRepresentation(body_ctx, "Body", "SweptSolid", [solid])


def make_cyl_solid(
    f: ifcopenshell.file,
    body_ctx,
    radius: float,
    length: float,
    axis: str = "Z",
):
    """Cylinder starting at local origin, extending +length along local X, Y, or Z."""
    pos2d = f.createIfcAxis2Placement2D(f.createIfcCartesianPoint((0.0, 0.0)), None)
    profile = f.createIfcCircleProfileDef("AREA", None, pos2d, float(radius))
    if axis == "Z":
        pos3d = f.createIfcAxis2Placement3D(f.createIfcCartesianPoint((0.0, 0.0, 0.0)), None, None)
    elif axis == "X":
        pos3d = f.createIfcAxis2Placement3D(
            f.createIfcCartesianPoint((0.0, 0.0, 0.0)),
            f.createIfcDirection((1.0, 0.0, 0.0)),
            f.createIfcDirection((0.0, 1.0, 0.0)),
        )
    elif axis == "Y":
        pos3d = f.createIfcAxis2Placement3D(
            f.createIfcCartesianPoint((0.0, 0.0, 0.0)),
            f.createIfcDirection((0.0, 1.0, 0.0)),
            f.createIfcDirection((1.0, 0.0, 0.0)),
        )
    else:
        raise ValueError(f"Unsupported axis: {axis}")
    zdir = f.createIfcDirection((0.0, 0.0, 1.0))
    solid = f.createIfcExtrudedAreaSolid(profile, pos3d, zdir, float(length))
    return f.createIfcShapeRepresentation(body_ctx, "Body", "SweptSolid", [solid])


def add_pset(f: ifcopenshell.file, product, pset_name: str, props: dict) -> None:
    pset = ifcopenshell.api.run("pset.add_pset", f, product=product, name=pset_name)
    pset.GlobalId = det_guid(f"pset:{product.GlobalId}:{pset_name}")
    ifcopenshell.api.run("pset.edit_pset", f, pset=pset, properties=props)


def create_element(
    f: ifcopenshell.file,
    storey,
    ifc_class: str,
    name: str,
    predefined_type: str,
    object_type: str,
    rep,
    cx_mm: float,
    cy_mm: float,
    z0_mm: float,
    rz_rad: float = 0.0,
    tag: str | None = None,
):
    elem = ifcopenshell.api.run(
        "root.create_entity",
        f,
        ifc_class=ifc_class,
        name=name,
        predefined_type=predefined_type,
    )
    elem.GlobalId = det_guid(f"elem:{ifc_class}:{name}")
    elem.ObjectType = object_type
    if tag is not None:
        elem.Tag = tag
    ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[elem])
    M = placement_matrix_m(cx_mm, cy_mm, z0_mm, rz_rad)
    ifcopenshell.api.run("geometry.edit_object_placement", f, product=elem, matrix=M)
    ifcopenshell.api.run("geometry.assign_representation", f, product=elem, representation=rep)
    return elem


def connect_segments(f: ifcopenshell.file, seg_a, seg_b, label: str) -> None:
    f.createIfcRelConnectsElements(
        det_guid(f"conn:{label}"),
        None,
        label,
        None,
        None,
        seg_a,
        seg_b,
    )


# ---------------------------------------------------------------------------
# Main Model Builder
# ---------------------------------------------------------------------------
def build_model(out_ifc_path: str) -> dict:
    f = ifcopenshell.api.run("project.create_file", version="IFC4")

    project = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcProject", name="hall_seed000_d000")
    project.GlobalId = det_guid("project:hall_seed000_d000")
    project.LongName = "Meridian Data Center Phase 1 - Data Hall 1"

    ifcopenshell.api.run("unit.assign_unit", f, length={"is_metric": True, "raw": "MILLIMETRE"})

    model_ctx = ifcopenshell.api.run("context.add_context", f, context_type="Model")
    body_ctx = ifcopenshell.api.run(
        "context.add_context",
        f,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=model_ctx,
    )

    # Spatial structure: IfcProject -> IfcSite -> IfcBuilding -> IfcBuildingStorey -> IfcSpace
    site = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcSite", name="Meridian Campus")
    site.GlobalId = det_guid("site:meridian")
    building = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuilding", name="Meridian DC Phase 1")
    building.GlobalId = det_guid("building:phase1")
    storey = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuildingStorey", name="Data Hall 1")
    storey.GlobalId = det_guid("storey:hall1")
    storey.Elevation = 0.0
    space = ifcopenshell.api.run(
        "root.create_entity", f, ifc_class="IfcSpace", name="Data Hall 1", predefined_type="INTERNAL"
    )
    space.GlobalId = det_guid("space:hall1")
    space.LongName = "Data Hall 1 (hall_seed000_d000)"

    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=project, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=site, products=[building])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=building, products=[storey])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=storey, products=[space])

    add_pset(
        f,
        space,
        "Pset_DCM_Space",
        {
            "HallId": "hall_seed000_d000",
            "LengthX_mm": HALL_LENGTH_X,
            "WidthY_mm": HALL_WIDTH_Y,
            "FinishedFloorElevation_mm": Z_FINISHED_FLOOR,
            "StructuralSlabElevation_mm": Z_STRUCTURAL_SLAB,
            "AccessFloorThickness_mm": ACCESS_FLOOR_THK,
            "PlenumClearDepth_mm": 865.0,
            "CeilingSoffitElevation_mm": Z_CEILING_SOFFIT,
            "MinClearHeight_mm": Z_MIN_CLEAR_HEIGHT,
            "SprinklerDeflectorElevation_mm": Z_CEILING_DEFLECTOR,
            "SprinklerStandoff_mm": SPRINKLER_STANDOFF,
            "TilePitch_mm": TILE_PITCH,
            "ServiceEntryX_mm": SERVICE_ENTRY_X,
            "ServiceEntryY_mm": SERVICE_ENTRY_Y,
        },
    )

    # Distribution Systems
    sys_telecom = ifcopenshell.api.run("system.add_system", f, ifc_class="IfcDistributionSystem")
    sys_telecom.GlobalId = det_guid("sys:CT-1")
    sys_telecom.Name = "CT-1 Telecom Cable Tray"
    sys_telecom.PredefinedType = "DATA"

    sys_power = ifcopenshell.api.run("system.add_system", f, ifc_class="IfcDistributionSystem")
    sys_power.GlobalId = det_guid("sys:BUS-1")
    sys_power.Name = "BUS-1 Power Busway"
    sys_power.PredefinedType = "ELECTRICAL"

    sys_chw = ifcopenshell.api.run("system.add_system", f, ifc_class="IfcDistributionSystem")
    sys_chw.GlobalId = det_guid("sys:CHW-1")
    sys_chw.Name = "CHW-1 Chilled Water"
    sys_chw.PredefinedType = "CHILLEDWATER"

    sys_fire = ifcopenshell.api.run("system.add_system", f, ifc_class="IfcDistributionSystem")
    sys_fire.GlobalId = det_guid("sys:FP-1")
    sys_fire.Name = "FP-1 Wet-Pipe Sprinkler"
    sys_fire.PredefinedType = "FIREPROTECTION"

    # -----------------------------------------------------------------------
    # 1. ACCESS FLOOR (35 mm panel, top at +/-0, following room outline)
    # -----------------------------------------------------------------------
    rep_floor = make_rect_solid(f, body_ctx, HALL_LENGTH_X, HALL_WIDTH_Y, ACCESS_FLOOR_THK)
    access_floor = create_element(
        f,
        storey,
        "IfcSlab",
        "Access Floor",
        "FLOOR",
        "AccessFloor",
        rep_floor,
        HALL_LENGTH_X / 2.0,
        HALL_WIDTH_Y / 2.0,
        Z_ACCESS_FLOOR_BOT,
        0.0,
        tag="AF-01",
    )
    add_pset(
        f,
        access_floor,
        "Pset_DCM_AccessFloor",
        {
            "Thickness_mm": ACCESS_FLOOR_THK,
            "TopElevation_mm": Z_FINISHED_FLOOR,
            "UndersideElevation_mm": Z_ACCESS_FLOOR_BOT,
            "StructuralSlabElevation_mm": Z_STRUCTURAL_SLAB,
            "PlenumClearDepth_mm": 865.0,
            "TilePitch_mm": TILE_PITCH,
            "UnderfloorTrayMinClearance_mm": UNDERFLOOR_TRAY_CLEAR,
        },
    )

    # -----------------------------------------------------------------------
    # 2. STRUCTURAL COLUMNS (6 x 600x600x3600 from FF 0 to soffit +3600)
    # -----------------------------------------------------------------------
    for col_name, grid_ref, cx, cy in STRUCTURAL_COLUMNS:
        col = create_element(
            f,
            storey,
            "IfcColumn",
            col_name,
            "COLUMN",
            "StructuralColumn",
            make_rect_solid(f, body_ctx, COLUMN_SIZE, COLUMN_SIZE, COLUMN_HEIGHT),
            cx,
            cy,
            0.0,
            0.0,
            tag=col_name,
        )
        add_pset(
            f,
            col,
            "Pset_DCM_Column",
            {
                "GridRef": grid_ref,
                "Width_mm": COLUMN_SIZE,
                "Depth_mm": COLUMN_SIZE,
                "Height_mm": COLUMN_HEIGHT,
                "BaseElevation_mm": 0.0,
                "TopElevation_mm": COLUMN_HEIGHT,
            },
        )

    # -----------------------------------------------------------------------
    # 3. CABINETS (128 Racks) & IN-ROW CRAHs (18 units) FROM ROW BAY SEQUENCES
    # -----------------------------------------------------------------------
    rack_count = 0
    inrow_crah_records = []
    chw_products = []
    power_products = []

    for rspec in ROW_SPECS:
        row_id = rspec["row"]
        y_center = rspec["y_center"]
        y_south = y_center - CAB_DEPTH / 2.0
        facing = rspec["facing"]
        rz = facing_to_rz(facing)

        x_cur = ROW_WEST_X
        cab_idx = 0
        crah_idx = 0

        for bay_idx, tok in enumerate(rspec["seq"], start=1):
            if tok == "CA":
                x_cur = CROSS_AISLE_EAST_X
                continue
            if tok in ("SP", "-600"):
                x_cur += 600.0
                continue
            if tok in ("C1", "N1"):
                cab_idx += 1
                rack_count += 1
                w = CAB_WIDTH_C1 if tok == "C1" else CAB_WIDTH_N1
                cx = x_cur + w / 2.0
                tag = f"RACK-{row_id}{cab_idx:02d}"
                taddr = tile_address(x_cur, y_south)
                rack = create_element(
                    f,
                    storey,
                    "IfcFurniture",
                    tag,
                    "USERDEFINED",
                    "Rack",
                    make_rect_solid(f, body_ctx, w, CAB_DEPTH, CAB_HEIGHT),
                    cx,
                    y_center,
                    0.0,
                    rz,
                    tag=tag,
                )
                add_pset(
                    f,
                    rack,
                    "Pset_DCM_Rack",
                    {
                        "Row": row_id,
                        "CabinetNumber": cab_idx,
                        "BayIndex": bay_idx,
                        "CabinetType": tok,
                        "TileAddress": taddr,
                        "Facing": facing,
                        "Width_mm": w,
                        "Depth_mm": CAB_DEPTH,
                        "Height_mm": CAB_HEIGHT,
                        "RU": CAB_RU,
                        "DesignPowerKW": CAB_POWER_KW,
                    },
                )
                x_cur += w
            elif tok == "CU":
                crah_idx += 1
                w = INROW_CRAH_W
                cx = x_cur + w / 2.0
                tag = f"CRAH-{row_id}{crah_idx:02d}"
                taddr = tile_address(x_cur, y_south)
                crah = create_element(
                    f,
                    storey,
                    "IfcUnitaryEquipment",
                    tag,
                    "AIRCONDITIONINGUNIT",
                    "CRAH",
                    make_rect_solid(f, body_ctx, INROW_CRAH_W, INROW_CRAH_D, INROW_CRAH_H),
                    cx,
                    y_center,
                    0.0,
                    rz,
                    tag=tag,
                )
                add_pset(
                    f,
                    crah,
                    "Pset_DCM_CRAH",
                    {
                        "Placement": "InRow",
                        "Row": row_id,
                        "TileAddress": taddr,
                        "Facing": facing,
                        "Width_mm": INROW_CRAH_W,
                        "Depth_mm": INROW_CRAH_D,
                        "Height_mm": INROW_CRAH_H,
                        "CapacityKW": 50.0,
                        "AirflowM3H": 9000.0,
                        "BranchSize": "DN50",
                        "ServiceClearanceFront_mm": 914.0,
                    },
                )
                chw_products.append(crah)
                inrow_crah_records.append((tag, row_id, cx, y_center))
                x_cur += w
            else:
                raise ValueError(f"Unknown bay token: {tok}")

    assert rack_count == 128, f"Expected 128 racks, built {rack_count}"

    # -----------------------------------------------------------------------
    # 4. PERIMETER CRAHs (4 units along south wall)
    # -----------------------------------------------------------------------
    perim_crah_records = []
    for tag, taddr, x_west, y_south in PERIMETER_CRAHS:
        cx = x_west + PERIM_CRAH_W / 2.0
        cy = y_south + PERIM_CRAH_D / 2.0
        crah = create_element(
            f,
            storey,
            "IfcUnitaryEquipment",
            tag,
            "AIRCONDITIONINGUNIT",
            "CRAH",
            make_rect_solid(f, body_ctx, PERIM_CRAH_W, PERIM_CRAH_D, PERIM_CRAH_H),
            cx,
            cy,
            0.0,
            facing_to_rz("NORTH"),
            tag=tag,
        )
        add_pset(
            f,
            crah,
            "Pset_DCM_CRAH",
            {
                "Placement": "Perimeter",
                "Row": "PERIMETER",
                "TileAddress": taddr,
                "Facing": "NORTH",
                "Width_mm": PERIM_CRAH_W,
                "Depth_mm": PERIM_CRAH_D,
                "Height_mm": PERIM_CRAH_H,
                "CapacityKW": 100.0,
                "AirflowM3H": 20000.0,
                "BranchSize": "DN100",
                "ServiceClearanceFront_mm": 914.0,
            },
        )
        chw_products.append(crah)
        perim_crah_records.append((tag, cx, cy))

    # -----------------------------------------------------------------------
    # 5. PDUs (6 units, front flush with row front face)
    # -----------------------------------------------------------------------
    for tag, serves_row, taddr, x_west, y_south, facing in PDU_SPECS:
        cx = x_west + PDU_W / 2.0
        cy = y_south + PDU_D / 2.0
        pdu = create_element(
            f,
            storey,
            "IfcElectricDistributionBoard",
            tag,
            "DISTRIBUTIONBOARD",
            "PDU",
            make_rect_solid(f, body_ctx, PDU_W, PDU_D, PDU_H),
            cx,
            cy,
            0.0,
            facing_to_rz(facing),
            tag=tag,
        )
        add_pset(
            f,
            pdu,
            "Pset_DCM_PDU",
            {
                "ServesRow": serves_row,
                "TileAddress": taddr,
                "Facing": facing,
                "Width_mm": PDU_W,
                "Depth_mm": PDU_D,
                "Height_mm": PDU_H,
                "RatingKVA": 225.0,
                "WorkingSpaceFront_mm": 900.0,
                "DedicatedElectricalSpaceAbove_mm": 1800.0,
            },
        )
        power_products.append(pdu)

    # -----------------------------------------------------------------------
    # 6. COLD-AISLE CONTAINMENT (CAC-BC & CAC-DE: 4 Roof Panels + 8 End Doors)
    # -----------------------------------------------------------------------
    for cac_tag, contains_rows, y_center in CAC_AISLES:
        for side_lbl, x0, x1 in CAC_ROOF_X_SPANS:
            rname = f"{cac_tag}-ROOF-{side_lbl}"
            roof = create_element(
                f,
                storey,
                "IfcRoof",
                rname,
                "FLAT_ROOF",
                "ContainmentRoof",
                make_rect_solid(f, body_ctx, x1 - x0, CAC_ROOF_WIDTH, CAC_ROOF_THK),
                (x0 + x1) / 2.0,
                y_center,
                CAC_ROOF_UNDERSIDE,
                0.0,
                tag=rname,
            )
            add_pset(
                f,
                roof,
                "Pset_DCM_Containment",
                {
                    "ContainmentTag": cac_tag,
                    "ContainsRows": contains_rows,
                    "ElementKind": "RoofPanel",
                    "Length_mm": x1 - x0,
                    "Width_mm": CAC_ROOF_WIDTH,
                    "Thickness_mm": CAC_ROOF_THK,
                    "UndersideElevation_mm": CAC_ROOF_UNDERSIDE,
                    "TopElevation_mm": CAC_ROOF_UNDERSIDE + CAC_ROOF_THK,
                },
            )
        for d_idx, x0, x1 in CAC_DOOR_X_SPANS:
            dname = f"{cac_tag}-DOOR-{d_idx}"
            door = create_element(
                f,
                storey,
                "IfcDoor",
                dname,
                "DOOR",
                "ContainmentDoor",
                make_rect_solid(f, body_ctx, CAC_DOOR_THK, CAC_ROOF_WIDTH, CAC_DOOR_HEIGHT),
                (x0 + x1) / 2.0,
                y_center,
                0.0,
                0.0,
                tag=dname,
            )
            add_pset(
                f,
                door,
                "Pset_DCM_Containment",
                {
                    "ContainmentTag": cac_tag,
                    "ContainsRows": contains_rows,
                    "ElementKind": "EndDoor",
                    "Thickness_mm": CAC_DOOR_THK,
                    "Width_mm": CAC_ROOF_WIDTH,
                    "Height_mm": CAC_DOOR_HEIGHT,
                },
            )

    # -----------------------------------------------------------------------
    # 7. SPRINKLER HEADS (63 Ceiling + 16 In-Aisle = 79 heads, F-101 & A-301)
    # -----------------------------------------------------------------------
    fire_products = []

    c_idx = 0
    for gy in CEILING_SPR_YS:
        for gx in CEILING_SPR_XS:
            c_idx += 1
            relocated = (gx, gy) in CEILING_SPR_RELOCATIONS
            ax, ay = CEILING_SPR_RELOCATIONS.get((gx, gy), (gx, gy))
            sname = f"SPR-C{c_idx:02d}"
            spr = create_element(
                f,
                storey,
                "IfcFireSuppressionTerminal",
                sname,
                "SPRINKLER",
                "SprinklerHead",
                make_cyl_solid(f, body_ctx, SPRINKLER_RADIUS, Z_CEILING_SOFFIT - Z_CEILING_DEFLECTOR, "Z"),
                ax,
                ay,
                Z_CEILING_DEFLECTOR,
                0.0,
                tag=sname,
            )
            add_pset(
                f,
                spr,
                "Pset_DCM_Sprinkler",
                {
                    "Mount": "Ceiling",
                    "DeflectorElevation_mm": Z_CEILING_DEFLECTOR,
                    "Standoff_mm": SPRINKLER_STANDOFF,
                    "NominalX_mm": gx,
                    "NominalY_mm": gy,
                    "ActualX_mm": ax,
                    "ActualY_mm": ay,
                    "RelocatedForColumn": relocated,
                },
            )
            fire_products.append(spr)

    a_idx = 0
    for cac_tag, _, y_aisle in CAC_AISLES:
        for ax in INAISLE_SPR_XS:
            a_idx += 1
            sname = f"SPR-A{a_idx:02d}"
            spr = create_element(
                f,
                storey,
                "IfcFireSuppressionTerminal",
                sname,
                "SPRINKLER",
                "SprinklerHead",
                make_cyl_solid(f, body_ctx, SPRINKLER_RADIUS, CAC_ROOF_UNDERSIDE - INAISLE_SPR_DEFLECTOR_Z, "Z"),
                ax,
                y_aisle,
                INAISLE_SPR_DEFLECTOR_Z,
                0.0,
                tag=sname,
            )
            add_pset(
                f,
                spr,
                "Pset_DCM_Sprinkler",
                {
                    "Mount": "InAisle",
                    "ContainmentTag": cac_tag,
                    "DeflectorElevation_mm": INAISLE_SPR_DEFLECTOR_Z,
                    "Standoff_mm": SPRINKLER_STANDOFF,
                    "ActualX_mm": ax,
                    "ActualY_mm": y_aisle,
                },
            )
            fire_products.append(spr)

    # -----------------------------------------------------------------------
    # 8. MEP ROUTING — THREE CONNECTED, CLASH-FREE, CODE-COMPLIANT NETWORKS
    # -----------------------------------------------------------------------
    # Flush face-to-face junctions guarantee 0.000 mm self-overlap AND 0.000 mm gap.

    # --- 8A. TELECOM CABLE TRAY CT-1 (683 W x 127 H, Under-Floor Z = -150 mm) ---
    tw2 = TRAY_W / 2.0  # 341.5 mm
    tray_z0 = TRAY_Z_CENTER - TRAY_H / 2.0  # -213.5 mm
    tray_segs_spec = [
        # (name, axis, x0, x1, y0, y1)  # full solid bounds
        ("CT-1-ENTRY", "X", 0.0, TRUNK_X_TRAY - tw2, HOT_AISLE_CD_Y - tw2, HOT_AISLE_CD_Y + tw2),
        ("CT-1-TRUNK", "Y", TRUNK_X_TRAY - tw2, TRUNK_X_TRAY + tw2, HOT_AISLE_AB_Y - tw2, HOT_AISLE_EF_Y + tw2),
        ("CT-1-AB", "X", TRUNK_X_TRAY + tw2, HEADER_END_X_AB, HOT_AISLE_AB_Y - tw2, HOT_AISLE_AB_Y + tw2),
        ("CT-1-CD", "X", TRUNK_X_TRAY + tw2, HEADER_END_X_CD, HOT_AISLE_CD_Y - tw2, HOT_AISLE_CD_Y + tw2),
        ("CT-1-EF", "X", TRUNK_X_TRAY + tw2, HEADER_END_X_EF, HOT_AISLE_EF_Y - tw2, HOT_AISLE_EF_Y + tw2),
    ]
    tray_elems = {}
    tray_total_len = 0.0
    for sname, axis, x0, x1, y0, y1 in tray_segs_spec:
        dx = x1 - x0
        dy = y1 - y0
        length = dx if axis == "X" else dy
        tray_total_len += length
        rep = make_rect_solid(f, body_ctx, dx, dy, TRAY_H)
        seg = create_element(
            f,
            storey,
            "IfcCableCarrierSegment",
            sname,
            "CABLELADDERSEGMENT",
            "CableTray",
            rep,
            (x0 + x1) / 2.0,
            (y0 + y1) / 2.0,
            tray_z0,
            0.0,
            tag=sname,
        )
        add_pset(
            f,
            seg,
            "Pset_DCM_Pathway",
            {
                "PathwayTag": "CT-1",
                "Service": "Telecom",
                "Zone": "UnderFloor",
                "Axis": axis,
                "Width_mm": TRAY_W,
                "Height_mm": TRAY_H,
                "Length_mm": length,
                "Elevation_mm": TRAY_Z_CENTER,
                "BottomElevation_mm": tray_z0,
                "TopElevation_mm": tray_z0 + TRAY_H,
                "ClearanceBelowAccessFloor_mm": Z_ACCESS_FLOOR_BOT - (tray_z0 + TRAY_H),
            },
        )
        tray_elems[sname] = seg

    for bname in ("CT-1-ENTRY", "CT-1-AB", "CT-1-CD", "CT-1-EF"):
        connect_segments(f, tray_elems["CT-1-TRUNK"], tray_elems[bname], f"{bname}_TO_TRUNK")

    # --- 8B. POWER BUSWAY BUS-1 (128 W x 147 H, Overhead Upper Z = +2990 mm) ---
    bw2 = BUS_W / 2.0  # 64.0 mm
    bus_z0 = BUS_Z_CENTER - BUS_H / 2.0  # 2916.5 mm
    bus_segs_spec = [
        ("BUS-1-ENTRY", "X", 0.0, TRUNK_X_BUS - bw2, HOT_AISLE_CD_Y - bw2, HOT_AISLE_CD_Y + bw2),
        ("BUS-1-TRUNK", "Y", TRUNK_X_BUS - bw2, TRUNK_X_BUS + bw2, HOT_AISLE_AB_Y - bw2, HOT_AISLE_EF_Y + bw2),
        ("BUS-1-AB", "X", TRUNK_X_BUS + bw2, HEADER_END_X_AB, HOT_AISLE_AB_Y - bw2, HOT_AISLE_AB_Y + bw2),
        ("BUS-1-CD", "X", TRUNK_X_BUS + bw2, HEADER_END_X_CD, HOT_AISLE_CD_Y - bw2, HOT_AISLE_CD_Y + bw2),
        ("BUS-1-EF", "X", TRUNK_X_BUS + bw2, HEADER_END_X_EF, HOT_AISLE_EF_Y - bw2, HOT_AISLE_EF_Y + bw2),
    ]
    bus_elems = {}
    bus_total_len = 0.0
    for sname, axis, x0, x1, y0, y1 in bus_segs_spec:
        dx = x1 - x0
        dy = y1 - y0
        length = dx if axis == "X" else dy
        bus_total_len += length
        rep = make_rect_solid(f, body_ctx, dx, dy, BUS_H)
        seg = create_element(
            f,
            storey,
            "IfcCableSegment",
            sname,
            "BUSBARSEGMENT",
            "Busway",
            rep,
            (x0 + x1) / 2.0,
            (y0 + y1) / 2.0,
            bus_z0,
            0.0,
            tag=sname,
        )
        add_pset(
            f,
            seg,
            "Pset_DCM_Pathway",
            {
                "PathwayTag": "BUS-1",
                "Service": "Power",
                "Zone": "Overhead",
                "Axis": axis,
                "Width_mm": BUS_W,
                "Height_mm": BUS_H,
                "Length_mm": length,
                "Elevation_mm": BUS_Z_CENTER,
                "BottomElevation_mm": bus_z0,
                "TopElevation_mm": bus_z0 + BUS_H,
                "MaxSupportSpacing_mm": BUS_MAX_SUPPORT_SPACING,
                "ClearanceBelowSprinkler_mm": Z_CEILING_DEFLECTOR - (bus_z0 + BUS_H),
            },
        )
        bus_elems[sname] = seg
        power_products.append(seg)

    for bname in ("BUS-1-ENTRY", "BUS-1-AB", "BUS-1-CD", "BUS-1-EF"):
        connect_segments(f, bus_elems["BUS-1-TRUNK"], bus_elems[bname], f"{bname}_TO_TRUNK")

    # --- 8C. CHILLED WATER PIPE CHW-1 (DN100, OD 168.3 jacket, Overhead Z = +2740 mm) ---
    pr = CHW_JACKET_R  # 84.15 mm
    chw_segs_spec = [
        # (name, axis, start_x, start_y, length)
        ("CHW-1-ENTRY", "X", 0.0, HOT_AISLE_CD_Y, TRUNK_X_CHW - pr),
        ("CHW-1-TRUNK", "Y", TRUNK_X_CHW, PERIM_GALLERY_Y - pr, (HOT_AISLE_EF_Y + pr) - (PERIM_GALLERY_Y - pr)),
        ("CHW-1-PERIM", "X", TRUNK_X_CHW + pr, PERIM_GALLERY_Y, PERIM_END_X - (TRUNK_X_CHW + pr)),
        ("CHW-1-AB", "X", TRUNK_X_CHW + pr, HOT_AISLE_AB_Y, HEADER_END_X_AB - (TRUNK_X_CHW + pr)),
        ("CHW-1-CD", "X", TRUNK_X_CHW + pr, HOT_AISLE_CD_Y, HEADER_END_X_CD - (TRUNK_X_CHW + pr)),
        ("CHW-1-EF", "X", TRUNK_X_CHW + pr, HOT_AISLE_EF_Y, HEADER_END_X_EF - (TRUNK_X_CHW + pr)),
    ]
    chw_elems = {}
    chw_total_len = 0.0
    for sname, axis, sx, sy, length in chw_segs_spec:
        chw_total_len += length
        rep = make_cyl_solid(f, body_ctx, pr, length, axis=axis)
        seg = create_element(
            f,
            storey,
            "IfcPipeSegment",
            sname,
            "RIGIDSEGMENT",
            "ChilledWaterPipe",
            rep,
            sx,
            sy,
            CHW_Z_CENTER,
            0.0,
            tag=sname,
        )
        add_pset(
            f,
            seg,
            "Pset_DCM_Pathway",
            {
                "PathwayTag": "CHW-1",
                "Service": "ChilledWater",
                "Zone": "Overhead",
                "Axis": axis,
                "NominalDiameter_mm": 100.0,
                "BareOuterDiameter_mm": CHW_BARE_OD,
                "MinInsulationThickness_mm": CHW_INS_MIN,
                "InsulationThickness_mm": (CHW_JACKET_OD - CHW_BARE_OD) / 2.0,
                "InsulatedOuterDiameter_mm": CHW_JACKET_OD,
                "Length_mm": length,
                "Elevation_mm": CHW_Z_CENTER,
                "BottomElevation_mm": CHW_Z_CENTER - pr,
                "TopElevation_mm": CHW_Z_CENTER + pr,
                "ClearanceBelowSprinkler_mm": Z_CEILING_DEFLECTOR - (CHW_Z_CENTER + pr),
            },
        )
        chw_elems[sname] = seg
        chw_products.append(seg)

    for bname in ("CHW-1-ENTRY", "CHW-1-PERIM", "CHW-1-AB", "CHW-1-CD", "CHW-1-EF"):
        connect_segments(f, chw_elems["CHW-1-TRUNK"], chw_elems[bname], f"{bname}_TO_TRUNK")

    # Assign systems
    ifcopenshell.api.run("system.assign_system", f, products=list(tray_elems.values()), system=sys_telecom)
    ifcopenshell.api.run("system.assign_system", f, products=power_products, system=sys_power)
    ifcopenshell.api.run("system.assign_system", f, products=chw_products, system=sys_chw)
    ifcopenshell.api.run("system.assign_system", f, products=fire_products, system=sys_fire)

    # -----------------------------------------------------------------------
    # 9. SUPPORTS & HANGERS (Diagnostic #4, respecting 1500 mm max on BUS-1)
    # -----------------------------------------------------------------------
    # All supports sit strictly inside permitted zones with >= 2.5 mm gap to hosts.
    support_count = 0

    # 9A. Busway supports (max spacing 1450 mm <= 1500 mm NFPA 70 Art. 368)
    # Bracket: 40 mm along run x 160 mm across x 24 mm high, Z in [2890, 2914]
    bus_sup_idx = 0
    for sname, axis, x0, x1, y0, y1 in bus_segs_spec:
        if axis == "X":
            span_start = x0 + 300.0
            span_end = x1 - 300.0
            if span_end <= span_start:
                positions = [(x0 + x1) / 2.0]
            else:
                n_int = max(1, int(math.ceil((span_end - span_start) / 1450.0)))
                positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            cy = (y0 + y1) / 2.0
            for px in positions:
                bus_sup_idx += 1
                support_count += 1
                sup_name = f"SUP-BUS-{bus_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "BuswaySupport",
                    make_rect_solid(f, body_ctx, 40.0, 160.0, 24.0),
                    px,
                    cy,
                    2890.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {
                        "Service": "Power",
                        "HostSegment": sname,
                        "MaxAllowedSpacing_mm": BUS_MAX_SUPPORT_SPACING,
                        "Elevation_mm": 2902.0,
                    },
                )
        else:
            # Avoid overlapping X-branch brackets at y=4500, 9900, 15300 by keeping >= 300 mm off junctions
            span_start = y0 + 350.0
            span_end = y1 - 350.0
            n_int = max(1, int(math.ceil((span_end - span_start) / 1450.0)))
            positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            cx = (x0 + x1) / 2.0
            for py in positions:
                bus_sup_idx += 1
                support_count += 1
                sup_name = f"SUP-BUS-{bus_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "BuswaySupport",
                    make_rect_solid(f, body_ctx, 160.0, 40.0, 24.0),
                    cx,
                    py,
                    2890.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {
                        "Service": "Power",
                        "HostSegment": sname,
                        "MaxAllowedSpacing_mm": BUS_MAX_SUPPORT_SPACING,
                        "Elevation_mm": 2902.0,
                    },
                )

    # 9B. Under-floor Cable Tray supports (spacing <= 1500 mm, Z in [-256, -216])
    tray_sup_idx = 0
    for sname, axis, x0, x1, y0, y1 in tray_segs_spec:
        if axis == "X":
            span_start = x0 + 350.0
            span_end = x1 - 350.0
            if span_end <= span_start:
                positions = [(x0 + x1) / 2.0]
            else:
                n_int = max(1, int(math.ceil((span_end - span_start) / 1500.0)))
                positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            cy = (y0 + y1) / 2.0
            for px in positions:
                tray_sup_idx += 1
                support_count += 1
                sup_name = f"SUP-CT-{tray_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "TraySupport",
                    make_rect_solid(f, body_ctx, 40.0, 720.0, 40.0),
                    px,
                    cy,
                    -256.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {"Service": "Telecom", "HostSegment": sname, "Elevation_mm": -236.0},
                )
        else:
            span_start = y0 + 450.0
            span_end = y1 - 450.0
            n_int = max(1, int(math.ceil((span_end - span_start) / 1500.0)))
            positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            cx = (x0 + x1) / 2.0
            for py in positions:
                tray_sup_idx += 1
                support_count += 1
                sup_name = f"SUP-CT-{tray_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "TraySupport",
                    make_rect_solid(f, body_ctx, 720.0, 40.0, 40.0),
                    cx,
                    py,
                    -256.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {"Service": "Telecom", "HostSegment": sname, "Elevation_mm": -236.0},
                )

    # 9C. CHW Pipe hangers/cradles (spacing <= 3000 mm, Z in [2605, 2625] -> >= 30.85 mm below jacket,
    # >= 5.45 mm clear even if pipe inflated extra +25.4 mm, and >= 2605 mm clear height!)
    chw_sup_idx = 0
    for sname, axis, sx, sy, length in chw_segs_spec:
        if axis == "X":
            span_start = sx + 400.0
            span_end = sx + length - 400.0
            if span_end <= span_start:
                positions = [sx + length / 2.0]
            else:
                n_int = max(1, int(math.ceil((span_end - span_start) / 3000.0)))
                positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            for px in positions:
                chw_sup_idx += 1
                support_count += 1
                sup_name = f"HNG-CHW-{chw_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "PipeHanger",
                    make_rect_solid(f, body_ctx, 50.0, 200.0, 20.0),
                    px,
                    sy,
                    2605.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {"Service": "ChilledWater", "HostSegment": sname, "Elevation_mm": 2615.0},
                )
        else:
            span_start = sy + 400.0
            span_end = sy + length - 400.0
            n_int = max(1, int(math.ceil((span_end - span_start) / 3000.0)))
            positions = [span_start + i * (span_end - span_start) / n_int for i in range(n_int + 1)]
            for py in positions:
                chw_sup_idx += 1
                support_count += 1
                sup_name = f"HNG-CHW-{chw_sup_idx:03d}"
                sup = create_element(
                    f,
                    storey,
                    "IfcBuildingElementProxy",
                    sup_name,
                    "USERDEFINED",
                    "PipeHanger",
                    make_rect_solid(f, body_ctx, 200.0, 50.0, 20.0),
                    sx,
                    py,
                    2605.0,
                    0.0,
                    tag=sup_name,
                )
                add_pset(
                    f,
                    sup,
                    "Pset_DCM_Support",
                    {"Service": "ChilledWater", "HostSegment": sname, "Elevation_mm": 2615.0},
                )

    # -----------------------------------------------------------------------
    # 10. SERVICE DROPS / TAPS / TERMINATIONS (Diagnostic #5)
    # -----------------------------------------------------------------------
    # Compact tap/drop boxes strictly inside permitted pathway zones (zero clash).
    drop_count = 0

    # 10A. 6 Busway tap-off boxes (one per rack row, offset horizontally from busway side)
    bus_tap_specs = [
        ("TAP-BUS-ROW-A", "A", 10800.0, HOT_AISLE_AB_Y - 120.0),
        ("TAP-BUS-ROW-B", "B", 10800.0, HOT_AISLE_AB_Y + 120.0),
        ("TAP-BUS-ROW-C", "C", 10800.0, HOT_AISLE_CD_Y - 120.0),
        ("TAP-BUS-ROW-D", "D", 10800.0, HOT_AISLE_CD_Y + 120.0),
        ("TAP-BUS-ROW-E", "E", 10800.0, HOT_AISLE_EF_Y - 120.0),
        ("TAP-BUS-ROW-F", "F", 10800.0, HOT_AISLE_EF_Y + 120.0),
    ]
    for tname, row_id, tx, ty in bus_tap_specs:
        drop_count += 1
        tap = create_element(
            f,
            storey,
            "IfcBuildingElementProxy",
            tname,
            "USERDEFINED",
            "BuswayTap",
            make_rect_solid(f, body_ctx, 180.0, 80.0, 120.0),
            tx,
            ty,
            BUS_Z_CENTER - 60.0,
            0.0,
            tag=tname,
        )
        add_pset(
            f,
            tap,
            "Pset_DCM_Termination",
            {"Service": "Power", "TargetRow": row_id, "Elevation_mm": BUS_Z_CENTER},
        )

    # 10B. 22 CHW branch taps (one per CRAH: 4 perimeter + 18 in-row, offset on CRAH side of header)
    row_to_header_y = {
        "A": HOT_AISLE_AB_Y,
        "B": HOT_AISLE_AB_Y,
        "C": HOT_AISLE_CD_Y,
        "D": HOT_AISLE_CD_Y,
        "E": HOT_AISLE_EF_Y,
        "F": HOT_AISLE_EF_Y,
    }
    for ctag, cx, cy in perim_crah_records:
        drop_count += 1
        tname = f"TAP-CHW-{ctag}"
        tx = max(TRUNK_X_CHW + 200.0, min(PERIM_END_X - 100.0, cx))
        ty = PERIM_GALLERY_Y - 170.0  # 130 mm clear of pipe center (45.85 mm clear of 84.15 jacket)
        tap = create_element(
            f,
            storey,
            "IfcBuildingElementProxy",
            tname,
            "USERDEFINED",
            "CHWBranchTap",
            make_rect_solid(f, body_ctx, 100.0, 80.0, 100.0),
            tx,
            ty,
            CHW_Z_CENTER - 50.0,
            0.0,
            tag=tname,
        )
        add_pset(
            f,
            tap,
            "Pset_DCM_Termination",
            {"Service": "ChilledWater", "TargetUnit": ctag, "Elevation_mm": CHW_Z_CENTER},
        )

    for ctag, row_id, cx, cy in inrow_crah_records:
        drop_count += 1
        tname = f"TAP-CHW-{ctag}"
        hy = row_to_header_y[row_id]
        sign = -1.0 if cy < hy else 1.0
        ty = hy + sign * 170.0
        tap = create_element(
            f,
            storey,
            "IfcBuildingElementProxy",
            tname,
            "USERDEFINED",
            "CHWBranchTap",
            make_rect_solid(f, body_ctx, 100.0, 80.0, 100.0),
            cx,
            ty,
            CHW_Z_CENTER - 50.0,
            0.0,
            tag=tname,
        )
        add_pset(
            f,
            tap,
            "Pset_DCM_Termination",
            {"Service": "ChilledWater", "TargetUnit": ctag, "TargetRow": row_id, "Elevation_mm": CHW_Z_CENTER},
        )

    # 10C. 6 Under-floor Telecom Tray drop collars (one per row, Z in [-84, -60] -> 25 mm below -35 panel)
    tray_drop_specs = [
        ("DROP-CT-ROW-A", "A", 10800.0, HOT_AISLE_AB_Y - 200.0),
        ("DROP-CT-ROW-B", "B", 10800.0, HOT_AISLE_AB_Y + 200.0),
        ("DROP-CT-ROW-C", "C", 10800.0, HOT_AISLE_CD_Y - 200.0),
        ("DROP-CT-ROW-D", "D", 10800.0, HOT_AISLE_CD_Y + 200.0),
        ("DROP-CT-ROW-E", "E", 10800.0, HOT_AISLE_EF_Y - 200.0),
        ("DROP-CT-ROW-F", "F", 10800.0, HOT_AISLE_EF_Y + 200.0),
    ]
    for dname, row_id, dx, dy in tray_drop_specs:
        drop_count += 1
        drp = create_element(
            f,
            storey,
            "IfcBuildingElementProxy",
            dname,
            "USERDEFINED",
            "TrayDrop",
            make_rect_solid(f, body_ctx, 200.0, 200.0, 24.0),
            dx,
            dy,
            -84.0,
            0.0,
            tag=dname,
        )
        add_pset(
            f,
            drp,
            "Pset_DCM_Termination",
            {"Service": "Telecom", "TargetRow": row_id, "Elevation_mm": -72.0},
        )

    # Ensure all relationship GUIDs, set orderings, and ISO-10303 header fields are deterministic
    for ua in f.by_type("IfcUnitAssignment"):
        ua.Units = tuple(sorted(ua.Units, key=lambda u: u.id()))
    for rel_i, rel in enumerate(f.by_type("IfcRelationship")):
        rel.GlobalId = det_guid(f"rel:{rel_i}:{rel.is_a()}")
        if rel.is_a("IfcRelContainedInSpatialStructure"):
            rel.RelatedElements = tuple(sorted(rel.RelatedElements, key=lambda e: e.id()))
        elif rel.is_a("IfcRelAssignsToGroup"):
            rel.RelatedObjects = tuple(sorted(rel.RelatedObjects, key=lambda e: e.id()))
    f.header.file_name.name = "model.ifc"
    f.header.file_name.time_stamp = "2026-01-01T00:00:00"

    # Write IFC4 file
    out_path = Path(out_ifc_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    f.write(str(out_path))

    # Build reconciliation log (Diagnostic #6)
    reconciliation = {
        "hall_id": "hall_seed000_d000",
        "project": "Meridian Data Center Phase 1 - Data Hall 1",
        "sheets_reconciled": ["A-101", "A-301", "A-601", "A-602", "E-101", "M-101", "F-101"],
        "notes_and_parameters": [
            {
                "sheet": "A-101",
                "item": "Room internal dimensions & floor tile grid",
                "extracted_value": "27000 x 21000 mm; 600 mm access-floor tile pitch, origin at SW corner (A01..AS35)",
                "how_applied": "Access floor IfcSlab spans X=[0,27000], Y=[0,21000]; all equipment placed on exact tile/row coordinates.",
            },
            {
                "sheet": "A-101",
                "item": "Row centerlines & aisle widths (Pitch Class C - Wide Hot)",
                "extracted_value": "Row Y centerlines: A=3000, B=6000, C=8400, D=11400, E=13800, F=16800 mm; Cold aisle 1200 clear, Hot aisle 1800 clear; 900 mm south perimeter CRAH depth",
                "how_applied": "All 6 cabinet rows placed at exact Y centerlines with 1200 mm cabinet depth; hot aisles at Y=4500, 9900, 15300 mm used for shared MEP headers.",
            },
            {
                "sheet": "A-101 / A-601",
                "item": "Cross aisle & bay accumulation",
                "extracted_value": "West start X=1800 mm (tile col D); Cross-aisle common east edge X=11400 mm; 1200 mm clear between containment doors (10200..11400); 128 cabinets (119 C1 at 600 mm, 9 N1 at 800 mm) + 18 in-row CRAHs",
                "how_applied": "Accumulated exact bay widths west-to-east per A-601 schedule; omitted bays (-600, 2-600) and SP positions left empty without re-spacing.",
            },
            {
                "sheet": "A-101 / A-301",
                "item": "Structural column grid & dimensions",
                "extracted_value": "6 columns, 600 x 600 mm on 8400 x 8400 mm grid at X={8400,16800,25200}, Y={8400,16800}; height 3600 mm from FF (0) to soffit (+3600)",
                "how_applied": "Modeled as 6 IfcColumn elements Z=[0,3600]; all MEP routes kept strictly clear of column footprints at all elevations.",
            },
            {
                "sheet": "A-301 / A-602",
                "item": "Vertical datums & pathway budget",
                "extracted_value": "FFL=0, Access-floor panel 35 mm thk (-35..0), Structural slab=-900 (865 mm plenum), Min clear height=+2600, Overhead pathway zone=515 mm (+2600..+3115), Ceiling soffit=+3600, Ceiling sprinkler deflector=+3575 (25 below soffit), Sprinkler standoff=460 mm",
                "how_applied": "BUS-1 placed at Z_center=+2990 ([2916.5, 3063.5], 511.5 mm below deflectors); CHW-1 at Z_center=+2740 ([2655.85, 2824.15], 55.85 mm above 2600); CT-1 in under-floor plenum at Z_center=-150 ([-213.5, -86.5]).",
            },
            {
                "sheet": "A-301",
                "item": "ANSI/TIA-942-B 8.6.2 under-floor tray clearance (Detail 2 & Note 3)",
                "extracted_value": "20 mm minimum clear below underside of 35 mm access-floor panel (top <= -55 mm)",
                "how_applied": "CT-1 top at -86.5 mm (51.5 mm clear below -35 mm panel); TrayDrop collars top at -60.0 mm (25.0 mm clear).",
            },
            {
                "sheet": "A-602 / A-101 / A-301",
                "item": "Cold-aisle containment CAC-BC & CAC-DE",
                "extracted_value": "2 roof panels/aisle (8400 x 1400 x 55.5 mm, underside +2000), 4 end doors/aisle (60 x 1400 x 2055.5 mm); in-aisle sprinkler deflectors at +1890 mm (110 mm below roof underside)",
                "how_applied": "4 IfcRoof panels over X=[1800..10200] & [11400..19800]; 8 flush exterior IfcDoor panels at X=[1740..1800], [10200..10260], [11340..11400], [19800..19860]; 16 in-aisle heads at Z=[1890..2000].",
            },
            {
                "sheet": "A-602 / E-101",
                "item": "Telecom cable tray CT-1 & Power busway BUS-1 section, separation, and supports",
                "extracted_value": "CT-1: 683 W x 127 H; BUS-1: 128 W x 147 H; 300 mm clear separation on >=1 axis (ANSI/TIA-942 7.3.1 Table 2); BUS-1 support at 1500 mm max (NFPA 70 Art. 368); entry at (0, 9900)",
                "how_applied": "CT-1 routed under-floor (Z=-150) and BUS-1 overhead (Z=+2990) giving 3003 mm vertical separation everywhere; BuswaySupport brackets spaced <=1450 mm along every BUS-1 segment.",
            },
            {
                "sheet": "A-601 / E-101 / M-101",
                "item": "PDU dimensions, working space, and dedicated electrical space",
                "extracted_value": "6 PDUs at 762 x 813 x 1959 mm, 225 kVA, front flush with served row, 1800 mm east of row end; 900 mm working space at front; 1800 mm dedicated electrical space above full PDU footprint (NFPA 70 110.26(E), no piping)",
                "how_applied": "All 6 PDUs placed at exact tiles AJ05..AK28; zero CHW piping enters any PDU footprint (minimum horizontal clearance >= 815 mm from PDU-01 to CHW-1-PERIM and >= 2600 mm from row headers).",
            },
            {
                "sheet": "A-602 / M-101",
                "item": "Chilled water pipe CHW-1 sizing, insulation, and CRAH service",
                "extracted_value": "DN100 (NPS 4), bare OD 114.3 mm, insulate 25 mm min (ASHRAE 90.1 / 25.4 mm clash rule), ASTM C585 jacket OD 168.3 mm coordinated for clash; serve 4 perimeter CRAHs (1200x900) and 18 in-row CRAHs (600x1200); entry at (0, 9900)",
                "how_applied": "Modeled at coordinated OD 168.3 mm (R=84.15 mm) at Z=+2740 (still >=2630.45 mm bottom and >=66.95 mm below BUS-1 even under an additional +25.4 mm inflation); reaches all 22 CRAHs within <=1500 mm horizontal.",
            },
            {
                "sheet": "F-101",
                "item": "Sprinkler grid, column relocation, and NFPA 13 rules",
                "extracted_value": "63 ceiling pendent heads on 3000 x 3000 grid from (1500,1500) with 2 heads relocated 60 mm clear of COL-B2 (16440,16500) and COL-C2 (25500,16440); 16 in-aisle heads under containment roofs (>1200 mm obstruction); 460 mm clear below deflectors; no sprinklers below access floor",
                "how_applied": "All 79 IfcFireSuppressionTerminal heads modeled at exact coordinates; all overhead services <=3063.5 mm (>=511.5 mm clear below ceiling deflectors); no service run wider than 683 mm (<1200 mm).",
            },
        ],
        "summary_metrics": {
            "racks": rack_count,
            "columns": len(STRUCTURAL_COLUMNS),
            "perimeter_crahs": len(PERIMETER_CRAHS),
            "inrow_crahs": len(inrow_crah_records),
            "pdus": len(PDU_SPECS),
            "containment_roofs": 4,
            "containment_doors": 8,
            "ceiling_sprinklers": 63,
            "inaisle_sprinklers": 16,
            "supports_and_hangers": support_count,
            "service_taps_and_drops": drop_count,
            "lengths_mm": {
                "CT-1_underfloor": round(tray_total_len, 2),
                "CT-1_overhead": 0.0,
                "BUS-1_underfloor": 0.0,
                "BUS-1_overhead": round(bus_total_len, 2),
                "CHW-1_underfloor": 0.0,
                "CHW-1_overhead": round(chw_total_len, 2),
                "total": round(tray_total_len + bus_total_len + chw_total_len, 2),
            },
        },
    }
    return reconciliation


def main() -> None:
    default_out = str(Path(__file__).resolve().parent / "model.ifc")
    out_ifc = sys.argv[1] if len(sys.argv) > 1 else default_out
    reconciliation = build_model(out_ifc)

    # Also write optional reconciliation.json next to the IFC file
    recon_path = Path(out_ifc).resolve().parent / "reconciliation.json"
    try:
        with open(recon_path, "w", encoding="utf-8") as fh:
            json.dump(reconciliation, fh, indent=2)
    except OSError:
        pass


if __name__ == "__main__":
    main()
