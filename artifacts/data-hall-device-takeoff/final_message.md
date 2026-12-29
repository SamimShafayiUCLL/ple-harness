### Deliverable

Delivered [submission.zip](file:///filesystem/final_batch4__electrical_task17_ec_0205_d100__blind/output/submission.zip) containing the five required files at the archive root:
- `takeoff.csv` (17 legend type marks: 15 active, 2 at zero quantity; 242 devices total)
- `locations.csv` (140 rows aggregated by `sheet, type_mark, grid_bay, condition` across `E-201`–`E-204`, `E-211`, and `E-231`–`E-233`)
- `bom.csv` (84 attribution rows across 32 `(type_mark, condition)` pairs + 17 `(PURCHASE)`/`(STOCK)` rows)
- `register.csv` (all 23 clauses `E-01` through `E-22`, including `E-04b`, mapped to governing project documents and standards)
- `basis.md` (full counting basis, revision/addendum precedence, unresolved symbols, condition split, assembly justifications, while-in-use hood omission statement, mounting heights, spare-stock/carton method, and priced summary)

---

### Key Results

- **Governing Issue (`C6` / `E-07`)**: All drawings are at Rev 2 (`2026-07-27`). **`ADD-02` (`2026-08-07`)** postdates Rev 2 and governs for the clouded Grid Bay `A1` area on `E-201`: **−4 `R1`** duplex receptacles deleted (2 `DRY-MASONRY`, 2 `RATED-2HR`) and **+2 `R2`** quadraplex receptacles added at positions #1 and #2 from the south (both `A1`, `DRY-MASONRY`). On the Rev 2 plans (`A-101`, `M-101`, `A-102`, `E-211`), **28 CRAH units** (4 perimeter + 24 in-row) are present and govern over `A-601`'s unrevised 12 in-row schedule line (`T-002` Note 5).
- **Match Lines & Enlarged Plans (`C1`, `C7` / `E-05`, `E-08`)**: Excluded 9 far-side match-line reference duplicates (7 on `E-201`, 2 on `E-202`) across `X = 14400 mm` and `Y = 14400 mm`; counted 50 active scheduled devices from enlarged plans (`E-231`: 22, `E-232`: 13, `E-233`: 15) with zero parent-plan overlap.
- **Keyed Notes (`C5` / `E-06`)**: Added 46 un-drawn keynote devices — `<1>` 8 `F1` (`DRY-MASONRY`, N/S bays `A1`–`A4`, `D1`–`D4`), `<2>` 28 `R5` (`DRY-STUD` per `task.md`, 28 CRAHs), `<3>` 6 `R7` (`ACCESS-FLOOR`, `PDU-01`–`PDU-06`), and `<4>` 4 `F1` (4 egress exit doors on `A-102`: `D-01`/`D-02` in `P-R1` → 2 `RATED-2HR`, `D-04`/`D-05` in `W-W`/`W-E` → 2 `DRY-STUD`; `D-03` has `EGRESS = NO`).
- **Unresolved Symbols (`C3` / `E-04`, `E-04b`)**: Two non-legend square-with-inscribed-diamond symbols excluded from all CSVs and documented in `basis.md`:
  1. `E-232` (`PDU GALLERY — 2 OF 7`), Grid Bay **`A4`** (`X ≈ 25203 mm, Y ≈ 5279 mm`)
  2. `E-233` (`PDU GALLERY — 6 OF 7`), Grid Bay **`C4`** (`X ≈ 25203 mm, Y ≈ 18720 mm`)
- **Zero-Instance Legend Marks (`C4` / `E-03`)**: `R8 = 0`, `F6 = 0`.
- **Final Device Counts (`E-01`)**:
  `R1 = 51`, `R2 = 8`, `R3 = 8`, `R4 = 6`, `R5 = 32`, `R6 = 4`, `R7 = 6`, `R8 = 0`, `J1 = 38`, `P1 = 7`, `F1 = 12`, `F2 = 4`, `F3 = 3`, `F4 = 6`, `F5 = 30`, `F6 = 0`, `D1 = 27` (**242 total**).
- **Condition Totals (`E-11`)**:
  `ACCESS-FLOOR = 36`, `CEILING = 33`, `DAMP = 14`, `DRY-MASONRY = 48`, `DRY-STUD = 72`, `EMERGENCY = 4`, `IG = 6`, `RATED-2HR = 29`.
- **Special Spec Disclosures (`E-13`, `E-14`, `E-15`)**: Extra-duty while-in-use hoods and gasketed wet-location plates required for the 36 `DAMP`/`R5` receptacles are stated in `basis.md` with no BOM line (not carried in catalogue); 29 `ACC-FIRESTOP-PAD` pads and 300 mm opposite-face separation are carried/noted for `RATED-2HR` partition `P-R1`; full `E-002` mounting heights (`460 mm AFF` to centre for `R1`–`R6`) are stated in `basis.md`.
- **Priced Totals (`E-18`–`E-21`)**:
  - **Basket Total (Work Required — Attribution Rows Sum)**: **`$17,995.21`** (all 17 catalogue items priced at their Band 2 rate earned by required quantity)
  - **Total Purchase Value (`(PURCHASE)`/`(STOCK)` Rows, 5% spare rounded up to whole cartons — informational only)**: **`$21,168.10`**