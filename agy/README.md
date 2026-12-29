# agy: Antigravity CLI harness on Gemini 4 Neon

Modified from the kit's `agy-gemini` sample (Apache-2.0, Google LLC; the licence
headers are kept). `agy -p` runs headless in the serve container with its
built-in tools off (`tools: []`); the task container is reached through
`task_mcp.py` over the relay, as in the sample.

**What the entry uses** (`submission.yaml`): the short prompt, the reminder of a missing deliverable, the resume after errors, our task tools,
and `apps.py`. The longer guidance, the ledger, the checks and the reviewer described below are switched off: over 8 dev tasks they gave the same
score at 76% more cost ([comparison](../docs/experiments.md)).

Our changes:

- `apps.py`: agy loads tool definitions only up to a size limit and drops the rest without an error, and it withholds tool results over 10 KB.
  The harness chooses what is loaded directly (whole small apps first), describes the other tools on request (`app_tool_info`) and saves long
  results in the task container ([measurements](../docs/experiments.md)).
- The agent's system prompt can be the guidance of the root `serve.py` (`SYSTEM_FULL`
  with the ledger lines, tool names rewritten to `mcp_task_<tool>`), imported as a
  module as `cc/serve.py` does. `/tmp/ledger.py` is installed in the task
  container, and the finish gates (missing deliverable, review round with lint
  and ledger gaps, brief final answer) run as follow-up turns of the same agy
  conversation (`--conversation`). Same switches: `PROMPT_STYLE`, `LINT`,
  `LEDGER`, `FINAL_CHECK`, `REVIEW_ROUNDS`.
- The independent reviewer (`VERIFY_ROUNDS`, 0 in `submission.yaml`): a fresh agy
  conversation checks the finished work against the task's documents and the
  worker gets one round to fix what it found. It is skipped on tasks with their
  own MCP servers. The deliverables are backed up around every round.
- A run that stops before its answer is resumed in the same conversation. agy
  itself retries a 429 or a 503, but one HTTP 500 or 400 ends its run.
- `timeoutSeconds` on every MCP server: agy otherwise gives up on a tool call
  after 180 s and drops its output, while a command may run 600 s.
- `task_mcp.py` comes from `cc/task_mcp.py` (tools `bash`, `read_file`,
  `write_file`, `edit_file`, `view_image`; minutes left after each result), with
  results kept under agy's 10,240 bytes: `read_file` returns whole lines and the
  offset to go on from, `view_image` says when it scaled an image down.
- A process runner that works on Windows (stops only the agy process it started).
- Model: `gemini-4-neon-<effort>` (`AGY_EFFORT`, default `xhigh`). The effort is
  part of the model name; `--effort` is not passed.
