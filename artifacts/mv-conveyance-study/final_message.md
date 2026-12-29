The pre-35% 13.8 kV conveyance study package for **Pacific Crest Space Force Annex (FA4610-26-R-0031, Project PCSFA 24-0117)** has been completed and packaged to:

- [submission.zip](file:///filesystem/final_batch4__electrical_task12_conveyance_study__blind/output/submission.zip) containing at the zip root:
  - `conveyance_study.xlsx` — all 11 template sheets (`Items`, `Segments`, `Structures`, `Pulls`, `Alternatives`, `Takeoff`, `LaborRates`, `EquipmentRates`, `Markups`, `Register`, `Findings`) with live cascading formulas across `LaborRates`, `Takeoff`, `Alternatives`, and `Items`.
  - `conveyance_study_report.md` — full engineering study report covering all seven circuits, labor hours, rates used, cost per linear foot of all 34 evaluated alternatives, 10% design schedules, pulling calculations, and all Government-furnished document errors with corrections.

### Recommended Conveyances & Summary Results

| Item | Feeder | Recommended Type | Conductor / Cable | Sets | Design I (A) | Gov. Ampacity/Set (A) | Length (ft) | Labor (MH) | Direct Cost ($) | Total Project Cost ($) | Cost / LF ($/LF) |
|:---:|:---:|:---:|:---|:---:|---:|---:|---:|---:|---:|---:|---:|
| **C01** | F1 | **CEDB** | `500 kcmil` | 2 | 640 | 331.5 | 827.4 | 587.1 | $184,817.32 | **$261,650.81** | **$316.25** |
| **C02** | F2 | **CEDB** | `500 kcmil` | 2 | 560 | 315.3 | 1,075.5 | 743.0 | $227,194.13 | **$321,644.82** | **$299.06** |
| **C03** | F3 | **CEDB** | `350 kcmil` | 1 | 400 | 410.1 | 409.0 | 169.0 | $43,438.50 | **$61,497.05** | **$150.37** |
| **C04** | CF-2 | **CEDB** | `250 kcmil` | 1 | 60 | 291.6 | 1,173.9 | 479.5 | $158,493.40 | **$224,383.35** | **$191.14** |
| **C05** | A-3 | **RMC** | `250 kcmil` | 2 | 200 | 160.0 | 400.0 | 530.5 | $147,514.98 | **$208,840.90** | **$522.10** |
| **C06** | F4 | **OH** | `1/0 AWG` ACSR / `250 kcmil` UG | 1 | 40 | 196.0 | 1,789.0 | 289.8 | $76,381.26 | **$108,135.00** | **$60.44** |
| **C07** | CF-1 | **CEDB** | `250 kcmil` | 1 | 120 | 291.6 | 661.9 | 256.6 | $76,281.89 | **$107,994.31** | **$163.15** |
| **TOTAL** | — | **5 CEDB, 1 OH, 1 RMC** | — | — | — | — | **6,336.7** | **3,055.5** | **$914,121.48** | **$1,294,146.24** | **$204.23** |

### Key Engineering & Estimating Highlights
- **Short-Circuit & Cable Sizing:** Backup fault duties (`14.2–16.5 kA @ 0.5 s` per Protective Device Settings Schedule Rev D) establish `250 kcmil` (`16.6 kA`) as the minimum MV cable size on all seven circuits (`PCSFA-IEDS 2.4`). For `C05` in `5 in RGS`, `350 kcmil` (`195 A`) is below `200 A`, `500 kcmil` jams (`D/d = 3.08`), and `750 kcmil` exceeds 40% fill (`40.7%`), making `2 sets` of `250 kcmil` (`320 A`) uniquely compliant.
- **Value-Engineered Routing:**
  - **`C03` (`CEDB` vs. admissible `P-1 HDD`):** Routing west of parking lot `P-1` and north of gas main `G-4` avoids saw-cutting, rebar, deep utility crossing, and manholes (0 MHs, `1x 350 kcmil`, `SWBP = 538.8 <= 600 lb/ft`), beating admissible `P-1` directional boring (`$70,165.58` TPC) by `$8,668.53` (12.4%).
  - **`C04` + `C07` Shared Corridor:** Sharing `320 ft` of `1x3` concrete-encased ductbank, `50 ft` `2x2` Mission Drive HDD (`84 in` cover below `W-12`), and `MH-SH-1` `(1030, 1074.5)` 50/50 while routing `C07` south of the `RR-SPUR-2` 12 ft rail zone and around the east bumper post avoids both an active-rail jack-and-bore crossing and a solo `C07` manhole.
  - **`C06` (`OH` vs. admissible `CEDB`):** Overhead pole line south of the congested industrial area (`y < 300`, 87.7% OH, 7 Class 3 wood poles, 0 MHs, clearing omitted retained tree `T-208`) saves `$234,482.65` TPC (68.4%) compared to `CEDB` (`$342,617.65` TPC).
  - **Redundancy & Pulling Verification:** Minimum Bus A (`C01`, `C03`) vs. Bus B (`C02`, `C06`) centerline separation outside the 50 ft exemption zones is `147.7 ft` (`>= 20 ft` per `PCSFA-IEDS 4.4`). All 14 recommended pulls pass tension, `600 lb/ft` approved-submittal SWBP, jam-ratio, and fill limits.
- **Estimating Basis & Markups:** Prevailing wages per `CA20260022 Mod 5` (`29 CFR 1.6(c)(2)(ii)(A)`), EP 1110-1-8 Vol. 7 Region VII fuel/FOG-adjusted equipment rates plus `RQ-26-0419` rentals, `Q-2608-114` materials adjusted for waste, `WPU102603` PPI (`1.023796`), and 9.5% tax; markups `JOOH = 9.5%`, `HOOH = 4.5%`, `Profit = 7.949418%`, `Bond = 1.303655%` (Sierra Surety Class B graduated × 1.03 for 15 mo), `Escalation = 1.01938759`, `Contingency = 5.0%`, `SIOH = 5.7%`, and `area_cost_factor_applied = 1` (`UFS 3-701-01 4-1.1`).
- **Government-Furnished Document Findings (`F-01`–`F-10`):** Reported and corrected all ten defects, including `E-001` Feeder `F1` pickup (`560 A` vs. Rev D `640 A`), `C-101` `W-12` depth (`72 in` vs. SUE QLA `56 in`), omitted tree `T-208`, `C-101` `0.8 ft/in` vs. `1.0 ft/in` DBH tree TPZs, `GEO-24-0117` Table 2 OSHA Type B misclassification of `B-7`/`B-10`, improper MILCON ACF `1.16` in the FY26 template, superseded Attachment J-3 Mod 2 vs. Mod 5, `TD-15AL-133` `1,000 lb/ft` vs. approved `600 lb/ft` SWBP, `T-0117-09` report date discrepancies, and `C-101` `AREA-CONGESTED` boundary slicing through `MB-1`.
- **Verification:** Re-opened and independently evaluated all workbook formulas (including five perturbation sensitivity checks on `LaborRates`, `EquipmentRates`, and `Markups`), geometry/continuity/setback/pulling constraints, and zip archive integrity with zero errors.