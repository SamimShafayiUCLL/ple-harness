I have rebuilt data hall `hall_seed000_d000` from the seven-sheet drawing set (`A-101`, `A-301`, `A-601`, `A-602`, `E-101`, `M-101`, `F-101`) and routed all three MEP services clash-free, connected, and code-compliant.

### Deliverables
- [solution.py](file:///workspace/dc_model__hall_seed000_d000__mep_routing/output/solution.py) — Self-contained Python script (`ifcopenshell` + `numpy` + stdlib only, no PNG reads, deterministic byte-for-byte output in ~2.1 s) that generates the IFC4 model to `sys.argv[1]` (defaulting to `output/model.ifc`) and writes `reconciliation.json` alongside it.
- [model.ifc](file:///workspace/dc_model__hall_seed000_d000__mep_routing/output/model.ifc) — Coordinated IFC4 model (436 solid `IfcElement`s, 10,670 entities, millimetre project units, 2D profiles, spatial hierarchy `IfcProject → IfcSite → IfcBuilding → IfcBuildingStorey → IfcSpace`, `IfcDistributionSystem` groupings, and `Pset_DCM_*` property sets).
- [reconciliation.json](file:///workspace/dc_model__hall_seed000_d000__mep_routing/output/reconciliation.json) — Drawing-note reconciliation log mapping extracted dimensions, datums, clearances, and code notes from all seven sheets to their implementation.

### Rebuilt Hall Background (Verified Against Drawing Pixels)
- **Hall & Access Floor**: `27000 × 21000 mm` (`45 × 35` tiles at `600 mm` pitch), `IfcSlab` (`FLOOR`) `35 mm` thick (`Z = [-35, 0]`), structural slab at `-900 mm` (`865 mm` plenum), ceiling soffit at `+3600 mm`.
- **Structural Columns (6)**: `IfcColumn` (`COLUMN`), `600 × 600 × 3600 mm` (`Z = [0, 3600]`) on the `8400 × 8400 mm` grid at `X ∈ {8400, 16800, 25200}`, `Y ∈ {8400, 16800}`.
- **Cabinets / Racks (128)**: `IfcFurniture` / `USERDEFINED` / `"Rack"`, `119 × C1 (600×1200×2000)` + `9 × N1 (800×1200×2000)` across Rows A–F (`Y = 3000, 6000, 8400, 11400, 13800, 16800 mm`), accumulated west-to-east from `X = 1800 mm` with common cross-aisle east edge at `X = 11400 mm`, omitting `SP` and `-600` bays without re-spacing, rotated about footprint centers (`0°` North for B/D/F, `180°` South for A/C/E).
- **CRAHs (22)**: `IfcUnitaryEquipment` (`AIRCONDITIONINGUNIT`, `"CRAH"`) — 4 perimeter units (`1200×900×2000`, tiles `B01, P01, AC01, AQ01`, facing North) + 18 in-row units (`600×1200×2000`, 3 per row).
- **PDUs (6)**: `IfcElectricDistributionBoard` (`DISTRIBUTIONBOARD`, `"PDU"`), `762×813×1959 mm`, `1800 mm` east of each row end with fronts flush to their served row (`AJ05, AK10, AJ14, AK19, AJ23, AK28`).
- **Cold-Aisle Containment (`CAC-BC`, `CAC-DE`)**: 4 `IfcRoof` panels (`8400×1400×55.5 mm`, `Z = [2000, 2055.5]` over `X = [1800..10200]` and `[11400..19800]`) + 8 exterior flush `IfcDoor` panels (`60×1400×2055.5 mm`, `Z = [0, 2055.5]`).
- **Sprinkler Heads (79)**: `IfcFireSuppressionTerminal` (`SPRINKLER`) — 63 ceiling heads (`Z = [3575, 3600]`, `3000 × 3000 mm` grid from `(1500, 1500)` with 2 column-relocated heads at `(16440, 16500)` and `(25500, 16440)`) + 16 in-aisle heads (`Z = [1890, 2000]` beneath `CAC-BC` and `CAC-DE`).

### Coordinated MEP Routing & Verification Results
All three services enter at `(0, 9900)` mm, use west-service-strip N–S trunks (`X < 1800 mm`), and serve all 6 rows via shared hot-aisle headers (`Y = 4500, 9900, 15300 mm`), plus a south perimeter CHW gallery header (`Y = 1500 mm`) to `CRAH-01..04`:

| Service | Class / Section | Tier Elevation (Z) | Zone | Centerline Length | Connected Comps | Row Coverage (Strict X / Rack) |
|---|---|---|---|---|---|---|
| **Telecom Tray (`CT-1`)** | `IfcCableCarrierSegment` (`683×127`) | `-150.0 mm` (`[-213.5, -86.5]`) | Under-floor plenum | `61.117 m` (5 segs) | 1 (`0.0 mm` to entry) | `88.8%–94.2%` / `100%` |
| **Power Busway (`BUS-1`)** | `IfcCableSegment` (`128×147`) | `+2990.0 mm` (`[2916.5, 3063.5]`) | Overhead upper | `61.072 m` (5 segs) | 1 (`0.0 mm` to entry) | `88.8%–94.2%` / `100%` |
| **Chilled Water (`CHW-1`)** | `IfcPipeSegment` (`OD 168.3` jacket / `114.3` bare) | `+2740.0 mm` (`[2655.85, 2824.15]`) | Overhead lower | `87.048 m` (6 segs) | 1 (`0.0 mm` to entry) | `88.8%–100.0%` / `100%` |
| **Total** | 16 axis-aligned segments | `0.0 m` in `0..2600` band | `61.12 m` UF / `148.12 m` OH | **`209.237 m`** | All 3 connected | All 22 CRAHs `≤ 1500.2 mm` 2D |

- **Schema & EXPRESS Rules**: `0` issues across schema validation and all IFC4 global, simpletype, and entity EXPRESS rules.
- **Clashes**: `0` hard clashes across all 436 solid elements (`max positive overlap = 0.0000 mm` bare; `0` clashes even under an additional `+25.4 mm` CHW insulation inflation).
- **Code Compliance**:
  - Headroom: overhead Z minimum `2605.0 mm ≥ 2600 mm` (`0` violations).
  - Sprinkler standoff: ceiling deflector clearance `511.5 mm ≥ 460 mm` (and `> 450 mm` NFPA 13 obstruction band); all 16 in-aisle heads placed beneath `1400 mm` containment roofs.
  - Tray–Busway separation: `3003.0 mm ≥ 300 mm` everywhere; under-floor tray clearance `51.5 mm ≥ 20 mm` below `-35 mm` access floor panel (ANSI/TIA-942-B 8.6.2).
  - PDU dedicated electrical space (`1800 mm` above PDU): `0` CHW violations (minimum horizontal PDU–CHW clearance `815.9 mm`).
  - Diagnostics: 132 supports/hangers (`BuswaySupport` max spacing `1439.6 mm ≤ 1500 mm` per NFPA 70 Art. 368; `TraySupport`; `PipeHanger`) and 34 taps/drops (`BuswayTap`, `CHWBranchTap`, `TrayDrop`), all clash-free and code-compliant.
- **Determinism**: Verified identical SHA-256 (`9bf1afd427a5945adeb2d4bf0113d77e9544c09730fe9f72083a1f5c902a9ca1`) across repeated runs from `/tmp`.