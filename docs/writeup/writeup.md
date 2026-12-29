# The harness we removed: what paid off on engineering tasks, and what did not

**In short.** We built a careful harness around Gemini 4 Neon: long guidance, a requirements ledger, self-review and an independent
reviewer. Then we measured it against the bare command-line agent on eight tasks. Both scored 0.57. Ours cost 76% more, so
we took it out. What we submit is the bare agent plus one repair: without it, the agent silently loses most of the tools of
tasks that bring their own apps. This text explains where the points go, why our checks did not bring them back, and how we found the lost tools.

## 1. What the score pays for

Each checked item earns `0.4 p + 0.6 O'`. `p` is the share of requirements met; `O'` compares the design's cost with the best known one and is
paid only if every hard check passes. A design that meets 27 of 28 requirements gets less than 0.4 if the last one is hard.

## 2. The entry (Figure 1)

![Figure 1](figure-1-architecture.png)

The Antigravity CLI (`agy`, pinned to 1.6.1) runs Neon at its highest effort. Its own file and shell tools are off; it works in the task container
through five tools of ours: shell, read, write, edit, view image. Around it stay only parts that keep a run alive or its tools reachable:

- **Apps** (section 6): the harness decides which app tools are loaded, describes the others on request, and saves long results in the container.
- **Recovery:** a server error or crash resumes the same session. One HTTP 500 otherwise ends the task.
- **Missing file:** if a deliverable does not exist at the end, the agent is asked again.
- **Time:** tool calls may run as long as a command may (10 minutes; the CLI alone gives up after 3), and every result shows the time left.

The removed parts are still in the code behind switches. Nothing refers to a specific task.

## 3. Where the points go (Figure 3)

![Figure 3](figure-3-failures.png)

45 graded trials on 12 tasks, all set-ups:

| | p | Score | Lost: requirements | Lost: gate | Lost: cost |
|---|---|---|---|---|---|
| Neon, 27 trials | 0.91 | 0.46 | 0.04 | 0.47 | 0.03 |
| Opus 5.5, 18 trials | 0.86 | 0.47 | 0.06 | 0.44 | 0.04 |

The agents meet nearly nine tenths of the requirements, and the gate takes almost half of the score. In 30 of 45 trials no item passed it. Four kinds of
misses recur:

**A limit missed by a hair.** In the cooling-tower task, five of six Neon trials exceeded a water limit by 0.05 to 0.09%; the sixth passed by 0.01%. In
the first, the agent had calculated a margin of 0.09% and called it safe. Our guidance asked for 0.5%. In one trial the agent priced that margin and still chose the cheaper design.

**A rule applied to a length instead of a thing.** A manhole is required within a given distance of every riser. Several trials read this as a maximum
cable length and built none. We added a sentence about exactly this kind of rule. A later trial had it in its prompt and made the same mistake.

**One missing row.** The same task wants every governing clause in a register. In eight of nine trials a hard row was missing, not always the same
one, and that closes the gate for all items. The clause had usually been read.

**A check that shares the author's mistake.** Two trials reported "601 of 601" and "659 of 659" checks passed and failed the gate. The checks used the
same reading as the design.

## 4. One task, start to finish: flushing a cooling-water system

Plan the cleaning, rinsing and passivation of eight pipe circuits: pumps, chemicals, schedule, disposal, cost. (Opus 5.5, full harness.)

**First, what governs?** The agent read the specification, the discharge permit and its revision, vendor data and drawings. It found that the revised permit keeps the
old metal limits, and listed conflicts between documents instead of silently choosing.

**Then size.** Lines were assigned to circuits; pump and flow for each circuit followed from velocity, head loss and pump curves.

**Then decide where the waste goes.** Here it slipped. The strong cleaning solution was hauled away, the rinse water sent to the sewer. Averaged over a rinse,
copper stays just below the permit's 1.0 mg/L. The plan cost $46,164, the agent reported 118 of 118 checks passed, and the answer scores 0.460.

**Then have someone else check it.** The reviewer, a fresh session, rebuilt the rinse from the documents and noticed that the permit calls its limits
"instantaneous". The first rinse volume carries 2.17 mg/L copper in three circuits, 1.02 in a fourth and 2.96 mg/L zinc in a fifth. An average would count only if the
rinse were collected and mixed, and the plan had no tank. All five rinses are now hauled. The plan costs 52% more and scores **0.925**. The grader's record
confirms the cause: discharge quality had failed on exactly these five circuits.

This is what a second engineer is for. It convinced us that the reviewer was worth its price. It was the only time.

## 5. The experiment that removed it

Eight tasks we had not tuned on, one run per side, same model, effort and tools. The decision rule was written before any score was seen: keep our harness at
+0.10 or more, drop it at 0 or less, otherwise keep it and call it unproven.

| Task | Ours | Bare |
|---|---|---|
| Device takeoff | 0.365, $18.66 | 0.365, $14.89 |
| Fire-test memo | 0.688, $9.74 | 0.635, $3.88 |
| Seismic diaphragm | 0.294, $19.84 | 0.318, $7.93 |
| Foundations | 0.528, $22.62 | 0.531, $13.09 |
| Frame extension | 0.657, $11.09 | 0.787, $6.66 |
| Landscape sheets | 0.857, $13.53 | 0.688, $6.92 |
| Cooling water | 0.369, $24.66 | 0.319, $17.19 |
| Cable sizing | 0.784, $16.78 | 0.895, $7.37 |
| **Mean** | **0.568, $17.12** | **0.567, $9.74** |

The difference is +0.0005 (standard error 0.034). By our rule we would have kept our harness. **We broke the rule**, because it had ignored cost, and
say so here. In one pair the two sides ran on different CLI versions; without it the difference is -0.007.

Scoring saved answers inside nine runs shows why. The self-review changed one score, by 0.01. The reviewer step took 15 to 54% of a run's cost and added 0.05 on
average, nearly all of it in the run of section 4; the other eight average 0.003. It did find real errors. But an item pays only when its last hard miss
is gone: in the Neon run of the cooling-water task the reviewer step cut the failed hard checks from as many as four per circuit to one or two, and no circuit passed.

**Two drafts and a judge between them** did not help either. A fresh session got both answers of each pair and had to settle every difference from the documents. It scored 0.016
below the mean of its drafts, against +0.08 needed by a rule we had set before. Two reasons are visible. The decisive errors are shared: both drafts of the device takeoff miss the same
two checks, so there is no difference to find. And where drafts differ, the session can take the wrong side: in the frame extension one draft was entirely right, and it delivered the other's error.

**Noise.** From the organisers' published spreads, two single runs on one task must differ by about 0.40 to mean anything. Early on we took a 0.679 for progress;
the next runs with nearly the same prompts gave 0.386 and 0.371.

## 6. A failure that no score would have explained

Twelve of the 29 development tasks bring their own apps: mail, calendar, files, CAD, a project tracker. Before our first such run we recorded what the CLI
really sends to the model. Of 263 app tools it sent 103. It loads the shortest definitions first, up to a size limit, and drops the rest without an error. On the
largest tasks, by our count, 212 of 353 are lost, among them sending mail, querying the database and **creating a work package**, which two development tasks demand.

The entry loads small apps whole, lists the rest and lets the model look them up. In a short test with recorded tools, Neon created the work package with this
repair. Without it, it made ten other tracker calls and created nothing.

On a task whose files can also be read with the shell, the repair changes nothing: 0.664 with it and 0.665 without over twelve runs. The first four runs had said -0.14. We could not
run the largest tasks, so the gain in points is unknown.

Lesson: check what reaches the model, not what you configured.

With its final settings the entry averages 0.51 at $10.15 over the 17 development tasks without apps, one run each.

## 7. Two models, one harness

The full harness also runs on the Claude Code CLI with Opus 5.5. The eight tasks of section 5, one run each:

| Task | Neon, bare | Neon, full | Opus 5.5, full |
|---|---|---|---|
| Device takeoff | 0.365 | 0.365 | 0.226 |
| Fire-test memo | 0.635 | 0.688 | 0.769 |
| Seismic diaphragm | 0.318 | 0.294 | 0.306 |
| Foundations | 0.531 | 0.528 | 0.758 |
| Frame extension | 0.787 | 0.657 | 0.779 |
| Landscape sheets | 0.688 | 0.857 | 0.831 |
| Cooling water | 0.319 | 0.369 | 0.925 |
| Cable sizing | 0.895 | 0.784 | 0.684 |
| **Mean** | **0.567** | **0.568** | **0.660** |
| Cost per task | $9.74 | $17.12 | $29.60 |

What holds for both models: the points are lost at the gate (section 3), and the self-review moves almost nothing. The reviewer paid off clearly once, on Opus. Opus costs three times
as much as bare Neon; with one run per task its lead is not proven.

## 8. Cost and scaling (Figure 2)

![Figure 2](figure-2-score-cost.png)

More compute did not buy points: the full harness spent 76% more for the same score, and our most expensive trial ($42.87) scored 0.312. Everything a model writes is read again
by every later call, so a written token costs about $23 per million over a session instead of $15. The plateau is the gate. All other requirements together hold back
0.04 points per trial, the gate 0.46.

## 9. Limits

- One run per task and side; 22 of the 45 trials are on three tasks we had tuned on.
- We read development graders to understand failures and used only general lessons. The harness never sees them.
- Neon and Opus ran on personal subscriptions and API credits, in Linux on a laptop, partly with a newer CLI (1.6.4) than the entry's. Judged tasks were scored with Claude Opus 5.5 as the
  judge. The committed artifacts
  cover 18 of the 29 development tasks: for each, the latest Neon run with the entry's settings, none chosen by score. The other 11 need apps we could not run.
- We built the harness, ran the experiments and wrote this text with the help of an AI coding assistant (Claude Code).

**Next:** the errors that close the gate are misreadings that a second look by the same model repeats. We would test drafts and reviewers from different models. We have not done that.

Code: <https://github.com/SamimShafayiUCLL/ple-harness>, Apache-2.0, based on the organisers' `agy-gemini` and `custom-openai` samples.
