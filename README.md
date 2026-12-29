# A lean Gemini 4 Neon harness for Physical-Engineering's Last Exam

Entry for Google's [Physical-Engineering's Last Exam (PLE)](https://ple-bench.com) competition, running on `google-cloud/gemini-4-neon`.

It is the Antigravity CLI (`agy`) with a short prompt and one repair: `agy` loads the tools of a task's own apps only up to a size limit and drops the
rest without an error. This harness chooses which are loaded, lets the model look up the others, and saves long results in the task container. We also built
long guidance, a requirements ledger, self-review and an independent reviewer. They did not raise the score, so they are switched off.

- [Writeup](docs/writeup/writeup.md) · [Experiments](docs/experiments.md) · [All graded runs](docs/writeup/runs.csv)

## What is where

| Path | Content |
|---|---|
| `submission.yaml` | the entry: installs the pinned `agy` 1.6.1 (`agy/install.sh`) and starts `agy/serve.py` (`harness.py` starts the same server) |
| `agy/` | the submitted harness; [`agy/apps.py`](agy/apps.py) is the repair of the app tools |
| `serve.py` | prompts, ledger and finish checks shared by the harnesses, and a standalone harness over the OpenAI-compatible API |
| `cc/` | the same harness on the Claude Code CLI, used for the comparison with Opus 5.5 |
| `artifacts/` | the entry's answers to 18 of the 29 development tasks; [sources](docs/writeup/artifact-sources.json) |

Nothing in the harness refers to a specific task, and it never reads graders or its own artifacts. Some code comments mention test tools (`dev/`) of our working
repository that are not part of this copy.

## Run it

You need Docker, [uv](https://docs.astral.sh/uv/) and access to `google-cloud/gemini-4-neon`.

1. Clone the official kit, `git clone https://github.com/google-research/ple && cd ple`, and follow its README for the model proxy and the development tasks.
2. Check the entry: `uv run python -m kit check <path to this repository>`
3. Run the development tasks: `uv run python eval/run.py <path to this repository>`

The switches in `submission.yaml` turn the removed parts back on: `PROMPT_STYLE=full LEDGER=1 LINT=1 FINAL_CHECK=1 REVIEW_ROUNDS=1 VERIFY_ROUNDS=1` is the full
harness of the comparison. `APP_TOOL_CHARS=100000000` gives `agy` all app tools at once, as the kit's sample does.

## Licence

Apache-2.0 ([LICENSE](LICENSE)). Based on the `custom-openai` and `agy-gemini` samples of [google-research/ple](https://github.com/google-research/ple); changed
files say so.
