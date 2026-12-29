Completed the 95% construction document condenser water heat rejection replacement design and federal life-cycle cost optimization for the Papago Federal Center (CUP, ANNEX, and LAB plants).

### Deliverable Packaged
- [submission.zip](file:///filesystem/final_batch4__mechanical_task3_ct_heat_lcc__blind/output/submission.zip) containing all 8 required files:
  - `CT_SCHEDULE_CUP.dxf`, `CT_SCHEDULE_ANNEX.dxf`, `CT_SCHEDULE_LAB.dxf` — cooling tower schedules (`M-CTWR-SCHD`), closed rectangular cell support outlines in M-401 Revision C plan coordinates (`M-CTWR-PLAN`), and revision title blocks (`G-TBLK`).
  - `CT_CALC_CUP.xlsx`, `CT_CALC_ANNEX.xlsx`, `CT_CALC_LAB.xlsx` — 5-sheet calculation workbooks (`DesignPoint`, `OffDesign` with 180 Phoenix scenario bins summing to 8,760.0 hr/yr, `WaterBalance`, `Energy`, and `LifeCycleCost`).
  - `constraint_register.csv` — 161 atomic requirement rows citing exclusively adopted governing documents and clauses (zero superseded, cancelled, or non-adopted authorities).
  - `design_basis.md` — governing criteria, conflict resolutions, methodology, selected designs, margins, and required declarations.

### Key Design Basis & Conflict Resolutions
- **Weather & Freeze Basis (Phoenix Sky Harbor 72278023183, 2022–2024 `FM-15`/`FM-16`, 26,527 paired observations, mean barometric pressure 28.7221 inHg = 97,264.1 Pa):**
  - Design point wet-bulb: 1.0% annual WB (75.0 °F) + 5.0 °F (**UFC 3-410-01 2-4.2.4**) = **80.0 °F**.
  - Failure-case (N-1) redundancy wet-bulb: 0.4% annual WB (76.0 °F) + 5.0 °F (**GSA PBS-P100 5.1.3** + **UFC 3-410-01 2-4.2.4**; **RFI-031 Response 1**) = **81.0 °F**.
  - 99.6% annual dry-bulb = **41.0 °F** (> 32.0 °F threshold per **DC-02 5.4**) -> `BASINHEATER = NO`.
- **Evaporation Formulation:** **`SATURATED-EXIT`** (EnergyPlus `calculateWaterUsage` `EvapLoss::MoistTheory`) applied consistently across schedules, water balance sheets, allocation/discharge checks, and LCC pricing.
- **Conflicts Resolved:**
  - `CONFLICT 1: ADOPTED UFC 3-410-01 2-4.2.4 | SET ASIDE GSA PBS-P100 5.3.1`
  - `CONFLICT 2: ADOPTED UFM 3-230-13 5 February 2026 (Chapter 5, 5-2, 5-3, Appendix A) | SET ASIDE UFC 3-230-13 1 March 2023 (Chapter 5, 5-2, 5-3, Appendix A)`
  - `CONFLICT 3: ADOPTED M-401 Revision C | SET ASIDE M-401 Revision B`
- **Economic Basis (10 CFR Part 436 Subpart A, EC-01, 2025 NIST Annual Supplement `NISTIR 85-3273-40`):** Base date 1 Oct 2025, 1-year construction + 25-year service (`SS-304`/`SS-316`) -> **26-year study period**, DOE real discount rate **3.0%** (`UPVNonFuel = 16.905969`, `UPVStarElectricity = 15.335223` for West/Mountain Commercial Electricity, `UPVStarWater = 21.777005` at 1.9704% real escalation).

### Summary of Selected Plants & Results

| Parameter | CUP | ANNEX | LAB |
|---|---|---|---|
| Selected Cells | 4 × CTX-0600-S | 4 × CTX-0600-S | 3 × CTX-0900-H |
| Material / Eliminator / Motor | SS-304 / DE-2 (0.002%) / 20 hp 91.7% | SS-304 / DE-2 (0.002%) / 20 hp 91.7% | SS-304 / DE-2 (0.002%) / 20 hp 91.7% |
| Design Flow (`GPMTOTAL` / per cell) | 1,800.0 / 450.0 gpm | 1,800.0 / 450.0 gpm | 2,025.0 / 675.0 gpm |
| Scheduled `CWSDESIGN` / Achieved `CWS_F` | 86.0 / 85.36 °F | 86.5 / 85.69 °F | 87.0 / 85.99 °F |
| Achieved `CWR_F` / `Range_F` / `Approach_F` | 98.02 / 12.66 / 5.36 °F | 99.38 / 13.68 / 5.69 °F | 100.58 / 14.60 / 5.99 °F |
| Redundancy N-1 @ 81 °F WB (Capacity) | 917.8 tons (>= 820) | 945.9 tons (>= 880) | 1,233.8 tons (>= 1,070) |
| Reset (`CWSMIN` / `CWSOFFSET`) | 65.5 °F / +11.45 °F | 79.3 °F / +11.60 °F | 57.4 °F / +8.75 °F |
| `COC` / Max Allowable (`PSI` at CWR) | 4.14 / 4.1421 (5.6004) | 4.00 / 4.0009 (5.6002) | 3.875 / 3.8794 (5.6009) |
| Annual Plant Energy (`kWh`) | 2,127,791 | 3,595,017 | 3,170,683 |
| Peak Coincident Demand / MCC Spare (`kW`) | 514.85 / 528.00 | 571.10 / 590.00 | 634.06 / 641.14 (post-RFI-034) |
| Annual Makeup / Allocation (`kgal/yr`) | 9,576.7 / 10,300 | 12,589.9 / 12,600 (PW-LTR-019) | 16,951.7 / 17,400 |
| Peak Day Makeup / Blowdown (`gal/day`) | 49,096 / 11,830 | 52,844 / 13,181 | 73,508 / 18,926 |
| Investment (`USD`) | $786,200 | $786,200 | $926,220 |
| Design `LCC_USD` | $5,645,530 | $7,638,600 | $7,767,764 |
| Basic Design `BasicDesignLCC_USD` | $5,891,408 | $7,900,808 | $8,064,176 |
| **Net Savings (`USD`)** | **$245,878** | **$262,208** | **$296,411** |
| **Governing Constraint (Relative Margin)** | `electrical capacity` (0.0249) | `water allocation` (0.0008) | `electrical capacity` (0.0110) |

All three plants were independently parsed from the final `submission.zip`, verified against M-401 Revision C and S-401 Revision C CAD geometry (including visual layout inspection), recomputed from the DXF schedules, and confirmed compliant across all thermal, hydraulic, redundancy, envelope, water chemistry, allocation/discharge, electrical, siting, structural, acoustic, motor efficiency, and federal LCC requirements.