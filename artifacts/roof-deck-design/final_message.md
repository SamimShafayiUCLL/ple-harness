The completed roof deck design deliverable for **Building A of the DC-2 Helena Data Centre** has been packaged and verified at:

* `/filesystem/final_batch4__structural_task7_roof_deck_design__blind/output/submission.zip` (41,929 bytes)

### Deliverable Contents (Root of `submission.zip`)
1. **`deck_design.xlsx`** — Complete 6-sheet workbook matching the template schema (`Zones`, `DesignBasis`, `Drifts`, `CalcSummary`, `Diaphragm`, `BOM`).
2. **`roof_deck_plan.dxf`** — Project-grid plan in feet (`origin = Grid 1-A`, X along Grids 1→9, Y along Grids A→G) with 14 closed `LWPOLYLINE` zone rectangles on `S-DECK-ZONE`, 3 zone `TEXT` labels placed inside their zones on `S-DECK-TEXT`, roof framing on `S-FRAMING`, framed openings (`RO-1`, `RO-2`, `RO-3`) on `S-OPENING`, plus grids and annotations.
3. **`constraint_register.xlsx`** — `Register` sheet containing **145 verified governing requirements** across all 19 governing project documents and published standards (`T-118`, `OBD-DC2-A Rev A`, `DC2-A-STR Rev C`, `EOR-DC-RD-01 Rev 2`, `LAT-2026-003 Rev 1`, `SNOW-2026-014 Rev 0`, `USGS ASCE 7-22 RC-III Site Class D`, `NORDECK B-36`, `Deck Stock Availability 2026-07`, `CP-RD-2026 Rev 0`, schedules, current drawings, `UFC 1-200-01`, `UFC 3-301-01`, and `29 CFR 1926 Subpart R`), with zero superseded/non-governing citations, ≤ 8 numbers per row, and every numerical value verified against its source clause.
4. **`design_basis.md`** — Full engineering narrative covering document precedence and conflict resolution, gravity/snow/uplift and seismic design bases, in-plane FEM diaphragm analysis and classification, stiffness tuning, and cost optimization.

---

### Key Engineering Results

#### 1. Governing Design Basis (`DesignBasis`)
* **Snow (`SNOW-2026-014 Rev 0`, `EOR-DC-RD-01 Rev 2` §5):** $p_g = 63$ psf (RC-II basis), $C_e = 0.90$, $C_t = 1.0$, $I_s = 1.10$ (applied once) → $p_f = 43.66$ psf, $\gamma = 22.19$ pcf, $h_b = 1.968$ ft.
* **Roof Live Load (`UFC 3-301-01` Table E-1 Item 51, `EOR-DC-RD-01 Rev 2` §4):** Unreduced $L_r = 20.0$ psf ($A_t = 18\text{ ft}^2 \le 200\text{ ft}^2$).
* **Wind Uplift (`EOR-DC-RD-01 Rev 2` §6):** $V = 115$ mph (RC-III, Exposure C, $h = 32$ ft) → $q_h = 29.93$ psf, $a = 12.8$ ft ($2a = 25.6$ ft); Zone 3 corners $-101.2$ psf, Zone 2 perimeter $-74.2$ psf, Zone 1 $-47.3$ psf, Zone 1' $-32.3$ psf.
* **Seismic & Lateral (`USGS ASCE 7-22 RC-III Site Class D`, `EOR-DC-RD-01 Rev 2` §7, `LAT-2026-003 Rev 1`):** $S_{DS} = 0.44$, $I_e = 1.25$, $R = 3.25$ (OCBF, $\Omega_0 = 2.0$, $\rho = 1.0$), $W_{\text{seismic}} = 18.0 + 0.20(43.659) = 26.73$ psf ($p_f > 30$ psf), $F_{px} = 195.43$ kip (gross roof area $43,200\text{ ft}^2$, $C_s = 0.16923$ within $[0.110, 0.220]$), $\text{WIND\_X} = 118.0$ kip, $\text{WIND\_Y} = 152.0$ kip, classification = **`semi-rigid`**.
* **Procurement (`OBD-DC2-A Rev A` §5, `Deck Stock Availability 2026-07`):** 16 gage excluded (14-week mill order > 9-week allowance); only ex-stock 22, 20, and 18 gage (2–4 weeks) are eligible.

#### 2. Scheduled Snow Drifts (`Drifts`)
| Location | Face | Peak Surcharge (psf) | Band From (ft) | Band To (ft) | Governing Rule |
|---|---|---:|---:|---:|---|
| `MEP-PH-1` | `W` | **104.28** | 60.00 | 41.20 | Leeward ($l_u = 120$ ft, full height) |
| `SCR-N` | `S` | **89.46** | 163.67 | 147.54 | Windward (relocated Rev C IFC face at $y = 163.67$ ft) |
| `PARAPET` | `N` | **34.01** | 180.00 | 167.74 | Windward parapet (truncated at $h_c = 1.532$ ft, $w = 8h_c$) |
| `RTU-1` | `E` | **98.17** | 36.00 | 53.70 | Windward ($l_u = 204$ ft, full height) |

#### 3. Optimal Deck Zoning, Stiffness Tuning & Performance (`Zones`, `CalcSummary`)
The design uses **2 gages** (`18`, `22`), **3 attachment patterns**, **3 zones**, and **14 axis-aligned rectangles** on the 6 ft × 6 ft grid (42,192 sf net area; all 28 cells touched by `RO-1`, `RO-2`, `RO-3` voided; zero button punch on 18 ga; all zones $\ge 36/7$ and $n_s \ge 3$ satisfying Clause 10.4 everywhere):

| Zone | Gage | Support Pattern | Sidelap | $n_s$ | Rects | Area (sf) | $G'$ (kip/in) | Gov. Scenario | Shear (plf) | Gravity (psf) | Uplift (psf) |
|---|---:|---|---|---:|---:|---:|---:|---|---:|---:|---:|
| **`Z1`** | 18 | `36/9` | `SCREW-10` | 5 | 2 | 8,640 | 45.6 | **`S04`** | 1,005.5 / 1,225.7 | 160.94 / 177.0 | 94.90 / 119.75 |
| **`Z2`** | 22 | `36/9` | `BP` | 4 | 4 | 15,768 | 17.6 | **`S04`** | 478.6 / 521.5 | 103.51 / 106.0 | 68.74 / 74.50 |
| **`Z3`** | 18 | `36/7` | `SCREW-10` | 3 | 8 | 17,784 | 26.8 | **`S02`** | 632.3 / 742.7 | 160.94 / 177.0 | 67.93 / 93.14 |

* Placing softer 22 ga button-punched deck (`Z2`, $G' = 17.6$ kip/in) along the 24 ft South relief band (`[18, 210] × [0, 24]`) sheds X-seismic load away from the stiff Grid A frames (`k = 55 kip/in` each) so the $\Omega_0$-amplified `S10` collector force stays below the `58.0 kip` splice cap, while stiff 18 ga screwed deck (`Z1` at East/West ends, `Z3` in drift and opening corridors) controls `S08` deflection well below `1.60 in` and satisfies Zone 3 corner uplift (`18 ga 36/9`).

#### 4. In-Plane Diaphragm Results (`Diaphragm`)
| Scenario | Dir | Max Shear (plf) | Max Deflection (in) | Chord Force (kip) | Collector Force (kip) | Classification |
|---|---|---:|---:|---:|---:|---|
| `S05` (Wind X) | X | 396.3 | 0.515 (≤ 1.60) | 11.74 (≤ 38.0) | 15.68 (≤ 58.0) | `semi-rigid` ($\Delta_d/\Delta_f = 0.57$) |
| `S06` (Wind Y) | Y | 733.3 | 1.066 (≤ 1.60) | 23.49 (≤ 38.0) | 16.39 (≤ 58.0) | `semi-rigid` ($\Delta_d/\Delta_f = 1.15$) |
| `S07` (Seismic X) | X | 666.0 | 0.829 (≤ 1.60) | 19.17 (≤ 38.0) | 28.19 (≤ 58.0) | `semi-rigid` ($\Delta_d/\Delta_f = 0.52$) |
| `S08` (Seismic Y) | Y | 1,005.5 | 1.367 (≤ 1.60) | 30.76 (≤ 38.0) | 21.77 (≤ 58.0) | `semi-rigid` ($\Delta_d/\Delta_f = 1.02$) |
| `S10` (Seismic X, $\Omega_0$) | X | 666.0 | 0.829 (≤ 1.60) | 19.17 (≤ 38.0) | **56.39** (≤ 58.0) | `semi-rigid` ($\Delta_d/\Delta_f = 0.52$) |

#### 5. Bill of Materials & Installed Cost (`BOM`, `CP-RD-2026 Rev 0`)
* **Deck Area:** `26,424 sf` (18 gage) + `15,768 sf` (22 gage) = `42,192 sf` net area (`$164,886.48`)
* **Support Fasteners (`HX-12`):** `19,120 ea` (`$25,812.00`)
* **Sidelap Connectors:** `8,868 ea` total (`5,364 ea SCREW-10` + `3,504 ea BP`, `$7,289.88`)
* **Indirect Set-Ups:** 3 zones (`$2,700`) + 14 rectangles (`$3,640`) + 2 gages (`$9,600`) + 3 patterns (`$4,200`) = `$20,140.00`
* **Total Installed Cost:** **`$218,128.36`** (within 0.4% of the relaxed zero-shear 14-rectangle MILP lower bound while passing all 10 scenarios and sensitivity checks).