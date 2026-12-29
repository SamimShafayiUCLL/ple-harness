# Experiments behind the writeup

Scores follow the contest's rule and come from the tasks' own graders, run on our machine; judged tasks used Opus 5.5 as the judge. Costs are at the contest's fixed
prices for Neon and the CLI's own figure for Opus. All graded runs: [runs.csv](writeup/runs.csv).

## 1. Full harness against the bare agent

**Set before any score was seen.** Eight development tasks we had not tuned on, one run per side, same commit, model (Neon, highest effort) and tools. `full`: guidance, ledger,
finish checks, one self-review, independent reviewer. `bare`: a short prompt, all of these off; the reminder of a missing file and the resume after errors stay on in both.

| Mean difference `full` - `bare` | Decision |
|---|---|
| +0.10 or more | keep `full` |
| 0 or less | submit `bare` |
| between | keep `full` and call its gain unproven |

**Result.**

| Task | `full` | `bare` | Difference |
|---|---|---|---|
| data-hall-device-takeoff | 0.365, $18.66 | 0.365, $14.89 | 0.000 |
| fire-test-validation-memo | 0.688, $9.74 | 0.635, $3.88 | +0.053 |
| seismic-diaphragm-shear | 0.294, $19.84 | 0.318, $7.93 | -0.024 |
| foundation-strategy | 0.528, $22.62 | 0.531, $13.09 | -0.003 |
| frame-extension-method | 0.657, $11.09 | 0.787, $6.66 | -0.130 |
| landscape-sheet-revision | 0.857, $13.53 | 0.688, $6.92 | +0.169 |
| cooling-water-flush-plan | 0.369, $24.66 | 0.319, $17.19 | +0.050 |
| lv-cable-sizing | 0.784, $16.78 | 0.895, $7.37 | -0.111 |
| **Mean** | **0.568, $17.12** | **0.567, $9.74** | **+0.0005** (standard error 0.034) |

**Exceptions and flaws.**
- By the rule we would have kept `full`. We submit `bare` with the app repair, because the rule ignored cost. That is an exception made after the result was known.
- A first `full` run on an earlier version was declared void before its score was seen, because its harness had a bug (tool calls ended after 180 s).
- The CLI updated itself from 1.6.1 to 1.6.4 during the comparison. Only in the fire-test pair do the two sides differ (`bare` 1.6.1, `full` 1.6.4); without that pair
  the difference is -0.007.
- After the first pair, two faults of our evaluator were fixed (folder names with spaces, the judge's address). The harness did not change.
- One run per side: from the organisers' published spreads, a single task needs a gap of about 0.40 to mean anything.

## 2. What each review step changed inside a run

The answer was saved before the self-review and before the reviewer, and graded later.

| Run | First answer | After self-review | After reviewer and fixes |
|---|---|---|---|
| Opus, cooling-water-flush-plan | 0.460 | 0.460 | 0.925 |
| Opus, data-hall-device-takeoff | 0.278 | 0.278 | 0.226 |
| Opus, division-26-specifications | 0.299 | 0.299 | 0.312 |
| Opus, frame-extension-method | 0.773 | 0.773 | 0.779 |
| Opus, seismic-diaphragm-shear | 0.294 | 0.294 | 0.306 |
| Neon, cooling-water-flush-plan | 0.322 | 0.322 | 0.369 |
| Neon, data-hall-device-takeoff | 0.383 | 0.383 | 0.365 |
| Neon, frame-extension-method | 0.654 | 0.654 | 0.657 |
| Neon, seismic-diaphragm-shear | 0.271 | 0.282 | 0.294 |

Self-review: +0.001 on average. Reviewer step: +0.054, and +0.003 without the first row.

## 3. The app tools `agy` drops

Measured on the pinned `agy` 1.6.1 in production mode against a recording stand-in for the Gemini API, with the real tool lists of two development tasks.

- `agy` sorts the tools marked for direct loading by the size of their definition, smallest first, sends them up to about 47,000-57,000 characters and drops the rest without an error.
  If all are marked, as in the kit's sample, a dropped tool cannot be called at all.
- 263 tools offered: 103 sent. 353 tools offered (put together from two recordings): 141 sent. Lost there: all file system tools, sending and searching mail, the
  database query, creating and listing work packages, creating wiki pages.
- A result over 10,240 bytes loses its middle, or everything if the tool was not loaded directly, with a pointer to a file the agent cannot open.

With `agy/apps.py`, 45 of the 353 are loaded directly (the small apps whole), and the others are listed, described on request and callable.

**A required action.** Two of the 12 development tasks with apps ask for a work package in a project tracker. In a short test with recorded tools, Neon created it with the repair;
without it, it made ten other tracker calls and created nothing. One run each.

**A full task.** `fill-compaction-acceptance`, whose files can also be read with the shell, graded by its own `test.sh`:

| | Runs | Mean | Cost |
|---|---|---|---|
| First round, with / without | 0.583, 0.620 / 0.704, 0.778 | 0.602 / 0.741 | |
| Second round, with / without | 0.694, 0.685, 0.778, 0.620 / 0.639, 0.704, 0.602, 0.565 | 0.694 / 0.627 | |
| All twelve, with / without | | 0.664 / 0.665 | $3.67 / $4.22 |

By the rule of the first round the repair would have left the entry. We ran a second round because the first had only four runs, and wrote its rule down first: only fresh runs count, and the
repair stays if it is not below. On this task it changes nothing that can be shown. The tasks with the largest apps did not fit on our machine.

## 4. The same harness on Opus 5.5

Ten development tasks, one run each, full harness on the Claude Code CLI at maximum effort: mean 0.591 at $30.90. On the eight tasks of section 1: Opus 0.660 at $29.60,
Neon 0.568 at $17.12. We had planned 17 tasks and stopped at ten for cost.

## 5. A third session that compares two drafts

A fresh session got both answers of each pair in section 1 (deliverable and closing message, nothing about scores), was told to list every difference, to settle each from the source
documents, to re-check the hard limits, and to deliver its own version. **Rule set before the first run:** build it into the entry at +0.08 or more over the mean of the two drafts.

| Task | `bare` draft | `full` draft | Third session | Cost of the third session |
|---|---|---|---|---|
| data-hall-device-takeoff | 0.365 | 0.365 | 0.348 | $6.12 |
| fire-test-validation-memo | 0.635 | 0.688 | 0.688 | $5.94 |
| seismic-diaphragm-shear | 0.318 | 0.294 | 0.282 | $6.43 |
| foundation-strategy | 0.531 | 0.528 | 0.531 | $10.33 |
| frame-extension-method | 0.787 | 0.657 | 0.645 | $5.58 |
| landscape-sheet-revision | 0.688 | 0.857 | 0.701 | $5.32 |
| cooling-water-flush-plan | 0.319 | 0.369 | 0.314 | $13.00 |
| lv-cable-sizing | 0.895 | 0.784 | 0.906 | $6.49 |

**Result: -0.016** (standard error 0.017) against the mean of the drafts. It is not in the entry.

- **The decisive errors are shared.** Both drafts of the device takeoff miss the same two checks. In the cooling-water task every hard check the better draft fails is, on four of the six
  circuits, also failed by the other. Comparing drafts shows nothing there.
- **Where the drafts differ, the third session can take the wrong side.** In the frame extension one draft passed every item and the other failed one rule on a third of them; the third
  session delivered the failing version. In the cooling-water task it brought back two errors that only one draft had. In the cable sizing it chose rightly.

## 6. What the entry's settings score

17 development tasks without apps, one run each: mean 0.515 at $10.15. These answers, and one for a task with apps, are in `artifacts/`: for each task the latest run
with the entry's settings, none chosen by score.
