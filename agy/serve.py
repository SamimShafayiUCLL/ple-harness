# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Antigravity CLI (`agy`) harness that runs one headless session per task.

Modified from the kit's `agy-gemini` sample. Our changes: the agent's system
prompt is the guidance of the root `serve.py` (imported as a module, as
`cc/serve.py` does), with the requirements ledger installed in the task
container and the finish gates (missing deliverable, review round with lint and
ledger gaps, brief final answer) run as follow-up turns of the same agy
conversation; `task_mcp.py` is the one of `cc/` (tools named as the guidance
names them); a dev mode that runs on the signed-in agy account; and a process
runner that also works on Windows; and the independent reviewer of `cc/serve.py`
(`VERIFY_ROUNDS`, default 0): a separate agy conversation with its own agent
definition (the root `VERIFIER_SYSTEM`), whose findings resume the worker's
conversation, with the deliverables backed up around each round.

`agy` runs in the serve container with its built-in local tools disabled
(`tools: []`). Instead, the model interacts with the task container through MCP:
`task_mcp.py` exposes container tools (`bash`, `read_file`, `write_file`,
`edit_file`, `view_image`) over `taskbridge.Relay`, and the task's own MCP servers
are proxied through the same relay. agy only loads tools up to a size limit, so
`apps.py` chooses which, and makes the others and long results reachable.

Runs that stop before answering (a lost connection, a rate limit, a server
error, a crash, no output for `STALL_SEC` seconds) are automatically resumed in
the same conversation: up to `MAX_RUNS` runs in a row that got nothing done, and
`MAX_RESUMES` resumes per turn. agy retries a 429 or a 503 itself, but one HTTP
500 ends its run (measured on 1.6.1).

Two modes:

  production (default)  `/opt/harness/bin/agy` with an isolated `HOME` holding
                        its settings, MCP config and agent; the Gemini API route
                        (`GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`) the
                        evaluator sets; model from `MODEL_NAME`.
  `AGY_LOCAL=1` (dev)   the user's own `agy` (`AGY_BIN`), signed in with their
                        account: no API key, no `HOME` override, no change to any
                        global agy file. Per-task config is session-only: the MCP
                        config and the agent live in the temporary workspace's
                        `.agents/` folder and the settings go in `--settings`.

Environment: `AGY_EFFORT` (`low`..`xhigh`; default `xhigh` for Gemini 4 Neon,
else `high`), `AGY_MODEL` (an `agy models` identifier, used as is), `AGY_BIN`,
`AGY_CONTEXT_WINDOW`, `CC_TRACE_DIR` (keep each run's raw stream there), and the
root `serve.py`'s switches `PROMPT_STYLE`, `LINT`, `LEDGER`, `FINAL_CHECK` and
`REVIEW_ROUNDS`, `VERIFY_ROUNDS` (and `VERIFY_WORLD=1` to review tasks that have
MCP servers of their own). `AGY_REVIEWER_SEC` sets the reviewer's time (30 min).
`TOOL_OUTPUT_MAX` (characters, default 9000) caps what one tool result shows the
model; `task_mcp.py` says what was cut and how to read the rest.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import importlib.util
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
# taskbridge.py is in the folder above; this file's own folder comes first on
# sys.path, so the root serve.py is loaded by path under another name.
if str(HERE) not in sys.path:  # loaded by path (the tests)
  sys.path.insert(0, str(HERE))
sys.path.insert(1, str(ROOT))
import taskbridge  # pylint: disable=g-import-not-at-top,g-bad-import-order
import apps as task_apps  # pylint: disable=g-import-not-at-top,g-bad-import-order

_spec = importlib.util.spec_from_file_location("ple_serve", ROOT / "serve.py")
base = importlib.util.module_from_spec(_spec)
sys.modules["ple_serve"] = base
_spec.loader.exec_module(base)
# what this file takes from the root serve.py: fail at once if one is renamed
for _name in (
    "SYSTEM_FULL", "SYSTEM_BASIC", "MISSING_PROMPT", "VERIFY_PROMPT",
    "REVIEW_PROMPT", "FINAL_PROMPT", "LINT_SCRIPT", "deliverable_paths",
    "FINAL_MIN_CHARS", "PROMPT_STYLE", "LINT", "FINAL_CHECK", "REVIEW_ROUNDS",
    "LEDGER", "LEDGER_SCRIPT", "LEDGER_PATH", "VERIFY_ROUNDS", "VERIFY_MAX_STEPS",
    "VERIFIER_SYSTEM", "VERIFIER_TASK", "VERIFIER_STOP", "FIX_PROMPT", "clip",
    "fix_prompt", "put_back", "restore_prompt",
):
  if not hasattr(base, _name):
    raise ImportError(f"the root serve.py no longer defines {_name}")

# dev mode on the signed-in account (never set in the evaluator)
LOCAL = os.environ.get("AGY_LOCAL") == "1"
LOCAL_BIN = os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe")
PINNED_BIN = "/opt/harness/bin/agy"
STOP_BEFORE_SEC = int(os.environ.get("AGY_STOP_BEFORE_SEC") or 90)
# agy is stopped and resumed after this long without output (longer than one
# command may run, 600 s)
STALL_SEC = int(os.environ.get("AGY_STALL_SEC") or 2400)
WATCH_SEC = float(os.environ.get("AGY_WATCH_SEC") or 30)
# SIGTERM is followed by a kill after this long
KILL_GRACE_SEC = 10
# runs of agy in a row without a finished tool call after which a turn (a prompt
# and its resumes) ends, and the resumes one turn may use in all (waits for a
# busy endpoint are not counted: the task's time limits those)
MAX_RUNS = 4
MAX_RESUMES = 20
# reminders of a missing deliverable
MAX_MISSING = 3
# server errors in a row, without a finished tool call, after which a turn ends
MAX_SERVER_ERRORS = 12
# a run that ended on a rate limit or a server error is resumed after this long
# times its number
BACKOFF_SEC = int(os.environ.get("AGY_BACKOFF_SEC") or 60)
BACKOFF_MAX_SEC = int(os.environ.get("AGY_BACKOFF_MAX_SEC") or 300)
# time kept for the final answer: this long, or a quarter of a short task's time
FINISH_MARGIN_SEC = 180
# bytes; Linux refuses one argument over 128 KiB (MAX_ARG_STRLEN), Windows a
# command line over 32 KiB
MAX_ARGV_PROMPT = 20_000 if os.name == "nt" else 100_000
# the independent reviewer: its time, the time to ask for its report once it is
# out, and the least time a task must have left for it to run
REVIEWER_SEC = int(os.environ.get("AGY_REVIEWER_SEC") or 30 * 60)
REVIEWER_STOP_SEC = 180
REVIEWER_MIN_LEFT_SEC = 40 * 60
BACKUP_DIR = "/tmp/.harness_backup"
# characters of app tool definitions loaded directly (apps.py); a huge number gives agy all of them, as the kit's sample does
APP_TOOL_CHARS = int(os.environ.get("APP_TOOL_CHARS") or task_apps.DIRECT_CHARS)
CANDIDATE_DIR = "/tmp/.harness_candidate"
WORKER_AGENT = "task-agent"
REVIEWER_AGENT = "reviewer-agent"
TASK_TOOLS = ("bash", "read_file", "write_file", "edit_file", "view_image")
# Models built into agy (`agy models`); agy applies its own compaction limit to
# each. gemini-4-neon needs agy 1.5 or newer (install.sh pins 1.6.1).
CATALOG = (
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.1-pro",
)
# Any other model runs as a custom model, which agy compacts only if
# settings.json gives it a token budget, once its token estimate passes the
# budget minus its output reserve (about 70k tokens, measured on agy 1.3.3
# and 1.4.10)
CUSTOM_SUFFIX = "-byom"
AGY_RESERVE = 70_000
# tokens; Gemini's context window (set AGY_CONTEXT_WINDOW for another)
CONTEXT_WINDOW = int(os.environ.get("AGY_CONTEXT_WINDOW") or 1_048_576)
RESUME = (
    "Your previous run was interrupted. Continue the task where you left off."
)
# How agy (a Go binary) reports a connection it lost or could not make, and the
# gateway's 500 for a stream its upstream ended early
TRANSPORT = re.compile(
    r"error sending request|unexpected EOF|: EOF\b|connection reset by peer|"
    r"connection refused|broken pipe|i/o timeout|TLS handshake timeout|"
    r"no such host|network issue connecting to the server|\(stream cut\)",
    re.IGNORECASE,
)
# A rate limit as agy reports it: its own `Error 429`, or a 5xx whose message is
# a rate limit or an exhausted quota
RATE_LIMIT = re.compile(
    r"Error 429\b|\bcode 429\b|RESOURCE_EXHAUSTED|Individual quota reached|"
    r"Error 5\d\d\b[\s\S]*?(?:RateLimitError|RESOURCE_EXHAUSTED|"
    r"Resource exhausted|resource_exhausted|Too Many Requests|Quota exceeded|"
    r"throttled|\b429\b)",
    re.IGNORECASE,
)
# A server error, which agy does not retry: "Error 500, Message: ..."
SERVER_ERROR = re.compile(r"\bError 5\d\d\b|\bcode 5\d\d\b", re.IGNORECASE)
# agy cannot reach its model endpoint at all (DNS, routing, the endpoint down):
# its error or stderr says so, and a resume right away fails the same way, or
# with "model not recognized" because the model list could not be loaded
NETWORK_DOWN = re.compile(
    r"no such host|network issue connecting to the server|network is unreachable|"
    r"temporary failure in name resolution|FetchAvailableModels failed|"
    r"failed to get load code assist response",
    re.IGNORECASE,
)
# A plan quota (dev mode) names when it resets: "Resets in 1h2m3s"
RESETS_IN = re.compile(r"Resets in ((?:\d+h)?(?:\d+m)?(?:\d+s)?)", re.IGNORECASE)


def reset_seconds(error: str) -> float | None:
  """Returns the seconds until a quota resets, from agy's error text, or `None`."""
  match = RESETS_IN.search(error)
  if not match or not match.group(1):
    return None
  parts = {unit: value for value, unit in re.findall(r"(\d+)([hms])", match.group(1))}
  return (
      int(parts.get("h", 0)) * 3600 + int(parts.get("m", 0)) * 60 + int(parts.get("s", 0))
  )


# agy's settings: no prompts, no telemetry. Production adds the Gemini API
# route (modelProvider); dev mode must not, so agy keeps the signed-in account.
SETTINGS = {
    "toolPermission": "always-proceed",
    "artifactReviewPolicy": "always-proceed",
    "allowNonWorkspaceAccess": True,
    "enableTelemetry": False,
    "showFeedbackSurvey": False,
    "showTips": False,
    "notifications": False,
}
# environment that would send agy to an API key instead of the account
API_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL")

AGENT = """---
name: {name}
description: {description}
tools: []
---

# System Prompt
{prompt}
"""
CONTAINER_NOTE = (
    "\n\nThese tools ({tools}) act inside the task container, and they are the"
    " only way to reach its files: nothing on the machine you run on is part of"
    " the task. Paths are container paths."
)
AGENT_DESCRIPTIONS = {
    WORKER_AGENT: "Works an engineering task in a remote Linux container through the task tools.",
    REVIEWER_AGENT: "Reviews finished work on an engineering task in a remote Linux container, read-only.",
}
NO_ANSWER = (
    "Stopped before a final answer; the work so far is in the task container."
)


def model_base() -> str:
  """Returns the model's name without a provider prefix or `-preview`."""
  name = os.environ.get("MODEL_NAME") or ("gemini-4-neon" if LOCAL else "")
  return name.rpartition("/")[2].removesuffix("-preview")


def effort() -> str:
  """Returns the reasoning effort: `AGY_EFFORT`, else the model's highest."""
  return os.environ.get("AGY_EFFORT") or (
      "xhigh" if model_base() == "gemini-4-neon" else "high"
  )


def agy_cmd() -> list[str]:
  """Returns agy's command: `AGY_BIN` (a path, or a command line for a test
  double), else the dev install or the pinned one."""
  value = os.environ.get("AGY_BIN") or (LOCAL_BIN if LOCAL else PINNED_BIN)
  if os.path.exists(value):
    return [value]
  return shlex.split(value) if os.environ.get("AGY_BIN") else [value]


def prompt_input(prompt: str) -> tuple[list[str], bytes | None]:
  """Builds `agy` command-line prompt arguments and optional stdin payload.

  Prompts exceeding `MAX_ARGV_PROMPT` bytes are passed via standard input as a
  single `stream-json` user message using `--input-format stream-json`.

  Args:
    prompt: The user prompt string to send to `agy`.

  Returns:
    A tuple of `(cli_args, stdin_bytes)`.
  """
  if len(prompt.encode()) <= MAX_ARGV_PROMPT:
    return ["-p", prompt], None
  message = {"event": "user", "message": {"role": "user", "content": prompt}}
  return ["--input-format", "stream-json", "-p="], (
      json.dumps(message) + "\n"
  ).encode()


def custom_model() -> tuple[str, dict[str, Any]] | None:
  """Returns the custom model slug and settings entry for non-catalog models.

  Configures a token budget of
  `max(CONTEXT_WINDOW - AGY_RESERVE, CONTEXT_WINDOW // 2 + AGY_RESERVE)` so
  `agy` triggers conversation compaction before overflowing the context window.

  Returns:
    A tuple of `(name, entry)`, or `None` for a catalog model, in dev mode, or
    when `AGY_MODEL` is set explicitly.
  """
  name = model_base()
  if LOCAL or os.environ.get("AGY_MODEL") or name in CATALOG:
    return None
  budget = max(CONTEXT_WINDOW - AGY_RESERVE, CONTEXT_WINDOW // 2 + AGY_RESERVE)
  return name + CUSTOM_SUFFIX, {
      "modelName": f"gemini-api://models/{name}",
      "maxTokens": budget,
  }


def model_slug() -> str:
  """Returns the `agy` model identifier string for `--model`.

  The effort is part of it (`gemini-4-neon-xhigh`): agy refuses `--effort` next
  to a model name that carries one. `AGY_MODEL` is used as is; a model outside
  agy's catalog gets its name from `custom_model`.
  """
  custom = custom_model()
  if custom:
    return custom[0]
  return os.environ.get("AGY_MODEL") or f"{model_base()}-{effort()}"


async def mcp_tools(session: taskbridge.Session, url: str) -> list[dict[str, Any]]:
  """Lists the tools offered by one of the task's MCP servers."""
  client = taskbridge.MCPClient(session, url, client="agy-gemini")
  await client.initialize()
  return await client.list_tools()


def read_stream(path: pathlib.Path) -> dict[str, Any]:
  """Parses a single run's `stream-json` output file.

  Args:
    path: Path to the JSONL stream output file written by `agy`.

  Returns:
    A dictionary containing `conversation`, `response`, `status`, `error`,
    `usage`, `tools` (Counter), `texts` (list of non-empty agent responses),
    `answered` (whether the last completed step was a response with text), and
    `ended_on_error` (whether no response or tool step followed agy's last
    error step).
  """
  out: dict[str, Any] = {
      "conversation": None,
      "response": None,
      "status": None,
      "error": None,
      "usage": {},
      "tools": collections.Counter(),
      "texts": [],
      "answered": False,
      "ended_on_error": True,
  }
  texts: dict[int, str] = {}
  lines = path.read_text(errors="replace").splitlines() if path.exists() else []
  for line in lines:
    try:
      event = json.loads(line)
    except ValueError:
      continue
    if not isinstance(event, dict):
      continue
    step = (
        event["step_update"]
        if isinstance(event.get("step_update"), dict)
        else {}
    )
    kind, state = step.get("step_type"), step.get("state")
    if event.get("event") == "init":
      out["conversation"] = event.get("conversation_id")
    elif kind == "agent_response":
      index = (
          step["step_index"] if isinstance(step.get("step_index"), int) else 0
      )
      texts[index] = texts.get(index, "") + str(step.get("text_delta") or "")
      out["ended_on_error"] = False
      if state == "DONE":
        out["answered"] = bool(texts[index].strip())
    elif kind:
      if kind in ("tool", "error_message"):
        out["ended_on_error"] = kind == "error_message"
      if kind == "tool" and state == "DONE":
        out["tools"][str(step.get("tool_name") or "?")] += 1
      # any later step means the preceding text was not the final answer
      if kind != "error_message" and state in ("ACTIVE", "DONE"):
        out["answered"] = False
    elif event.get("event") == "result":
      result = event["result"] if isinstance(event.get("result"), dict) else {}
      response = result.get("response")
      out.update(
          response=response if isinstance(response, str) else None,
          status=result.get("status"),
          error=result.get("error"),
          usage=result["usage"]
          if isinstance(result.get("usage"), dict)
          else {},
      )
  out["texts"] = [texts[i].strip() for i in sorted(texts) if texts[i].strip()]
  return out


def total_usage(runs: list[dict[str, Any]]) -> collections.Counter[str]:
  """Sums token usage over the runs without double counting.

  The `result` usage of a run that resumes a conversation (a resume, a review
  turn) is cumulative over the whole conversation, so the runs of one
  conversation are merged with a per-field maximum and only different
  conversations are added up.

  Args:
    runs: List of parsed stream dictionaries from `read_stream`.

  Returns:
    A counter of the integer usage fields.
  """
  latest: dict[Any, dict[str, int]] = {}
  for index, run in enumerate(runs):
    key = run.get("conversation") or ("run", index)
    merged = latest.setdefault(key, {})
    for k, v in run["usage"].items():
      if isinstance(v, int) and not isinstance(v, bool):
        merged[k] = max(merged.get(k, 0), v)
  usage: collections.Counter[str] = collections.Counter()
  for merged in latest.values():
    usage.update(merged)
  return usage


def run_answer(run: dict[str, Any]) -> str:
  """Returns the answer of one run: its response, else its last text."""
  answer = (run["response"] or "").strip() or (
      run["texts"][-1] if run["texts"] else ""
  )
  first, _, rest = answer.partition("\n")
  if first.startswith("{") and '"toolAction"' in first:
    answer = rest.strip()
  return answer


def final_message(runs: list[dict[str, Any]]) -> str:
  """Extracts the final answer from completed `agy` runs.

  Prefers the last run's final response, falling back to the last streamed text
  of any run if `agy` was stopped early. Strips any leading JSON line echoed
  from the finish tool's arguments.

  Args:
    runs: List of parsed stream dictionaries from `read_stream`.

  Returns:
    The cleaned final answer string, or `""` if no text was produced.
  """
  texts: list[str] = []
  for run in runs:
    texts.extend(run["texts"])
  answer = (runs[-1]["response"] or "").strip() or (texts[-1] if texts else "")
  first, _, rest = answer.partition("\n")
  if first.startswith("{") and '"toolAction"' in first:
    answer = rest.strip()
  return answer


def resume_wait(run: dict[str, Any], stalled: bool, n: int) -> float | None:
  """Returns the delay in seconds before resuming a run, or `None` to stop.

  Stalled runs and runs that lost their connection before producing an answer
  resume immediately (`0`). Runs that ended on a rate limit or a server error
  resume after `BACKOFF_SEC * (n + 1)` seconds. Because `agy` records the first
  error of a conversation in `result.error` even if an internal retry later
  succeeded, this checks `ended_on_error` to confirm the run actually stopped on
  that error. Any other run that stopped before its answer (`unfinished`: another
  error, a crash, an empty answer) resumes at once the first time, then after
  `BACKOFF_SEC * n` seconds.

  Args:
    run: The run's parsed stream, from `read_stream`.
    stalled: Whether the run was stopped for silence.
    n: How many runs before this one failed in a row.

  Returns:
    The seconds to wait before resuming, or `None` if the run answered.
  """
  if stalled:
    return 0
  error = str(run["error"] or "") if run["status"] == "ERROR" else ""
  if TRANSPORT.search(error) and not run["answered"]:
    return 0
  if is_busy(run):
    reset = reset_seconds(error)
    if reset is not None:
      return reset + 30
    return min(BACKOFF_SEC * (n + 1), BACKOFF_MAX_SEC)
  if unfinished(run):
    return min(BACKOFF_SEC * n, BACKOFF_MAX_SEC)
  return None


def unfinished(run: dict[str, Any]) -> bool:
  """Whether the run stopped before its answer: on an error, without a result
  (agy crashed), or with an empty response."""
  if run["answered"]:
    return False
  return run["status"] != "SUCCESS" or not (run["response"] or "").strip()


def is_offline(run: dict[str, Any], err_tail: str) -> bool:
  """Whether the run stopped, without an answer, because agy could not reach
  its endpoint (waited out like a busy endpoint while the task has time)."""
  if run["answered"]:
    return False
  error = str(run["error"] or "") if run["status"] == "ERROR" else ""
  return bool(NETWORK_DOWN.search(f"{error}\n{err_tail or ''}"))


def is_busy(run: dict[str, Any]) -> bool:
  """Whether the run ended on a rate limit, a spent quota or a server error."""
  error = str(run["error"] or "") if run["status"] == "ERROR" else ""
  return bool(run["ended_on_error"]) and bool(
      RATE_LIMIT.search(error) or SERVER_ERROR.search(error)
  )


def is_server_error(run: dict[str, Any]) -> bool:
  """Whether the run ended on a server error that is not a rate limit."""
  return is_busy(run) and not RATE_LIMIT.search(str(run["error"] or ""))


def kill_tree(proc: asyncio.subprocess.Process) -> None:
  """Stops agy and everything it started: the process this file started only.

  Args:
    proc: The agy process, started in its own process group on POSIX.
  """
  if proc.returncode is not None:
    return
  if os.name == "nt":
    subprocess.run(
        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
        capture_output=True,
        check=False,
    )
  else:
    with contextlib.suppress(ProcessLookupError, PermissionError):
      os.killpg(proc.pid, signal.SIGKILL)
  with contextlib.suppress(ProcessLookupError):
    proc.kill()


async def stop_tree(proc: asyncio.subprocess.Process) -> None:
  """Asks agy to stop (SIGTERM on POSIX), then kills what is left."""
  if proc.returncode is None and os.name != "nt":
    with contextlib.suppress(ProcessLookupError, PermissionError):
      os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(asyncio.TimeoutError):
      await asyncio.wait_for(proc.wait(), KILL_GRACE_SEC)
  kill_tree(proc)
  with contextlib.suppress(Exception):
    await asyncio.wait_for(proc.wait(), 10)


async def run_agy(
    argv: list[str],
    session: taskbridge.Session,
    *,
    env: dict[str, str],
    cwd: str,
    stream: pathlib.Path,
    stdin: bytes | None,
    until: float | None,
) -> tuple[bool, bool, str]:
  """Runs agy once, its stdout going to `stream`.

  Stops it when the task's time is nearly used (`until`, seconds from now) or
  when it prints nothing (stdout or stderr) for `STALL_SEC`. Works on Windows
  and POSIX; only the process started here (and its children) is ever stopped.

  Returns:
    `(stalled, timed_out, stderr_tail)`.
  """
  pipe = asyncio.subprocess.PIPE
  with stream.open("wb") as out:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        cwd=cwd,
        stdin=pipe if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=out,
        stderr=pipe,
        start_new_session=os.name != "nt",
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        ),
    )
  last = [time.monotonic()]
  tail: list[str] = []

  async def feed():
    with contextlib.suppress(ConnectionError, OSError):
      proc.stdin.write(stdin)
      await proc.stdin.drain()
      proc.stdin.close()

  async def pump_err():
    async for line in taskbridge.lines(proc.stderr):
      last[0] = time.monotonic()
      text = line.decode("utf-8", "replace").rstrip()
      print(f"agy: {text}", file=sys.stderr, flush=True)
      if text:
        tail[:] = (tail + [text[:500]])[-5:]
        await session.log(f"agy: {text}"[:2000])

  pumps = asyncio.gather(pump_err(), *([feed()] if stdin is not None else []))
  exited = asyncio.ensure_future(proc.wait())
  started = time.monotonic()
  stalled = timed_out = False
  try:
    while True:
      done, _ = await asyncio.wait({exited}, timeout=WATCH_SEC)
      if done:
        break
      now = time.monotonic()
      silent = now - last[0]
      with contextlib.suppress(OSError):  # agy's stdout counts as output too
        silent = min(silent, time.time() - stream.stat().st_mtime)
      if until is not None and now - started >= until:
        timed_out = True
        await session.log(f"agy: stopped {STOP_BEFORE_SEC} s before the time limit")
        break
      if silent > STALL_SEC:
        stalled = True
        break
  finally:
    exited.cancel()
    if proc.returncode is None:
      await asyncio.shield(stop_tree(proc))
    kill_tree(proc)  # whatever agy left behind, on every exit path
    with contextlib.suppress(Exception):
      await asyncio.wait_for(pumps, 10)
  return stalled, timed_out, " | ".join(tail)


class Gates:
  """The root serve.py's finish gates, applied between agy turns."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.deliverables: list[str] = []
    self.reviews = 0
    self.missing = 0
    self.verifies = 0
    self.candidate_backup: dict[str, tuple[str, str]] | None = None
    self.final_asked = False
    left = session.time_left()
    self.finish_margin = (
        float(FINISH_MARGIN_SEC) if left is None else min(FINISH_MARGIN_SEC, max(left, 0) / 4)
    )
    self.total_time = left

  async def say(self, text: str) -> None:
    print(f"agy: {text}", file=sys.stderr, flush=True)
    with contextlib.suppress(Exception):
      await self.session.log(f"agy: {text}"[:2000])

  async def setup(self) -> None:
    """Notes the deliverables and installs the ledger in the task container."""
    session = self.session
    self.deliverables = base.deliverable_paths(
        session.instruction or "", session.workdir
    )
    if self.deliverables:
      await self.say(f"deliverables: {self.deliverables}")
    if base.LINT:  # files newer than this marker are the ones the work changed
      with contextlib.suppress(Exception):
        await session.exec(
            f"touch {getattr(base, 'START_MARK', '/tmp/.harness_start')}", 10
        )
    if base.LEDGER:  # best effort: the task never fails because of the ledger
      try:
        await session.write_file(base.LEDGER_PATH, base.LEDGER_SCRIPT)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        await self.say(f"ledger not written: {str(exc)[:200]}")

  async def deliverable_state(self) -> tuple[bool, str]:
    """Lists each deliverable the task names, with a zip's contents."""
    if not self.deliverables:
      return True, ""
    lines, ok = [], True
    for path in self.deliverables:
      q = shlex.quote(path)
      try:
        result = await self.session.exec(
            f"if [ -d {q} ]; then find {q} -type f -size +0 -exec ls -l {{}} +"
            f" | head -60 | grep . || echo MISSING any file in {q};"
            f" elif [ -s {q} ]; then ls -l {q}; case {q} in *.zip) python3 -c"
            " 'import sys,zipfile;[print(\"  \",i.file_size,i.filename) for i"
            " in zipfile.ZipFile(sys.argv[1]).infolist()]' "
            f"{q} 2>&1 | head -60;; esac; else echo MISSING {q}; fi",
            30,
        )
        out = (result.get("output") or "").strip()
      except (taskbridge.TaskError, RuntimeError, ValueError) as exc:
        out = f"could not check {path}: {exc}"
      if out.startswith("MISSING") or "BadZipFile" in out:
        ok = False
      lines.append(out[:4000])
    return ok, "\n".join(lines)

  async def run_lint(self) -> str | None:
    """Runs the lint script on the deliverables; `None` if it could not run."""
    path = getattr(base, "LINT_PATH", "/tmp/.harness_lint.py")
    try:
      await self.session.write_file(path, base.LINT_SCRIPT)
      paths = " ".join(shlex.quote(p) for p in self.deliverables)
      result = await self.session.exec(f"python3 {path} {paths}", 60)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"lint skipped: {str(exc)[:200]}")
      return None
    if result.get("exit_code") != 0 or result.get("timed_out"):
      await self.say("lint skipped: the script did not run cleanly")
      return None
    return (result.get("output") or "").strip()[:3500]

  async def changed_files(self) -> str:
    """Lists files changed since the work began, outside /tmp (at most 80)."""
    mark = getattr(base, "START_MARK", "/tmp/.harness_start")
    dirs = " ".join(
        shlex.quote(d)
        for d in dict.fromkeys(
            [self.session.workdir, "/filesystem", "/app", "/output"]
        )
    )
    try:
      result = await self.session.exec(
          f"set --; for d in {dirs}; do [ -d \"$d\" ] && set -- \"$@\" \"$d\";"
          f" done; [ $# -gt 0 ] && find \"$@\" -xdev -type f -newer"
          f" {mark} -not -path '/tmp/*' -not -path '*/node_modules/*'"
          " -not -path '*/.cache/*' -not -path '*/__pycache__/*' 2>/dev/null"
          " | sort -u | head -80",
          30,
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"changed-files list skipped: {str(exc)[:200]}")
      return ""
    return (result.get("output") or "").strip()[:4000]

  async def lint_report(self) -> str:
    """Returns the automatic checks of the deliverable for the review prompt."""
    if not base.LINT:
      return ""
    parts = []
    if self.deliverables:
      found = await self.run_lint()
      if found:
        parts.append(f"Automatic checks of your deliverable found:\n{found}\n")
      elif found is not None:
        parts.append("Automatic checks found no formatting problems.\n")
    changed = await self.changed_files()
    if changed:
      parts.append(f"Files you created or changed outside /tmp:\n{changed}\n")
    return "".join(parts).rstrip("\n")

  async def ledger_report(self) -> str:
    """Returns the ledger's gaps for the review prompt ("" if none)."""
    if not base.LEDGER:
      return ""
    try:
      result = await self.session.exec(
          f"python3 {base.LEDGER_PATH} gaps --if-entries", 60
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"ledger skipped: {str(exc)[:200]}")
      return ""
    if result.get("exit_code") != 0 or result.get("timed_out"):
      return ""
    out = (result.get("output") or "").strip()[:3500]
    if not out:
      return ""
    return (
        f"Your requirements ledger (python3 {base.LEDGER_PATH} gaps) shows:\n"
        f"{out}\nClose every gap: check what has no evidence, fix what fails,"
        " and record the missing requirements and checks.\n"
    )

  def time_for_more(self) -> bool:
    """Whether enough time is left to ask the model for another round."""
    left = self.session.time_left()
    return left is None or left >= self.finish_margin + 300

  async def next_prompt(self, answer: str) -> str:
    """Returns the prompt of the next turn, or "" when the work may end.

    A missing deliverable always gets another round (while time allows); a
    complete one gets `REVIEW_ROUNDS` review rounds (the VERIFY prompt, with the
    lint report and the ledger's gaps) when over a third of the task's time is
    left. The independent reviewer and the brief-answer check come after it
    (`independent_review`, `final_prompt`).
    """
    if not self.time_for_more():
      return ""
    left = self.session.time_left()
    ok, state = await self.deliverable_state()
    if not ok:
      if self.missing >= MAX_MISSING:
        return ""
      self.missing += 1
      await self.say("finish refused: deliverable missing")
      return base.MISSING_PROMPT.format(state=state)
    if self.reviews < base.REVIEW_ROUNDS and (
        left is None or (self.total_time and left > self.total_time / 3)
    ):
      self.reviews += 1
      await self.say("asking for a review round")
      minutes = "unlimited" if left is None else int(left // 60)
      if base.PROMPT_STYLE != "full":
        return base.REVIEW_PROMPT.format(
            minutes=minutes, state=state or "(no path given)"
        )
      return base.VERIFY_PROMPT.format(
          minutes=minutes,
          state=state or "(no path given in the task)",
          lint="\n".join(
              p for p in (await self.lint_report(), await self.ledger_report())
              if p
          ),
      )
    return ""

  async def final_prompt(self, answer: str) -> str:
    """Returns the prompt asking once for a complete final answer, or ""."""
    if (
        base.FINAL_CHECK
        and not self.final_asked
        and len(answer) < base.FINAL_MIN_CHARS
        and self.time_for_more()
    ):
      self.final_asked = True
      await self.say("asking for the complete final answer")
      return base.FINAL_PROMPT
    return ""

  # -- the deliverables, backed up in the task container

  @staticmethod
  def checksum_cmd(path: str) -> str:
    """Returns a shell command that prints a checksum of a file or folder."""
    q = shlex.quote(path)
    return (
        f"if [ -f {q} ]; then sha256sum {q} | cut -d' ' -f1;"
        f" elif [ -d {q} ]; then find {q} -type f -exec sha256sum {{}} + |"
        " sort | sha256sum | cut -d' ' -f1; else echo MISSING; fi"
    )

  async def backup_deliverables(
      self, folder: str = BACKUP_DIR
  ) -> dict[str, tuple[str, str]] | None:
    """Copies each deliverable to `folder` in the task container.

    Returns:
      {path: (copy, checksum)}, or None if a copy failed.
    """
    kept: dict[str, tuple[str, str]] = {}
    try:
      await self.session.exec(f"rm -rf {folder} && mkdir -p {folder}", 30)
      for i, path in enumerate(self.deliverables):
        copy = f"{folder}/d{i}"
        result = await self.session.exec(
            f"cp -a {shlex.quote(path)} {copy} && {self.checksum_cmd(path)}",
            300,
        )
        lines = (result.get("output") or "").strip().splitlines()
        if result.get("exit_code") != 0 or not lines or lines[-1] == "MISSING":
          await self.say(f"backup of {path} failed: {' '.join(lines)[:200]}")
          return None
        kept[path] = (copy, lines[-1].strip())
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"backup of the deliverables failed: {str(exc)[:200]}")
      return None
    return kept

  async def restore_deliverables(
      self,
      kept: dict[str, tuple[str, str]],
      folder: str = BACKUP_DIR,
      who: str = "the reviewer",
  ) -> dict[str, str]:
    """Puts back any deliverable `who` changed or deleted, then drops the backup.

    The backup is kept if a deliverable could not be put back.

    Returns:
      {path: its backup} of each deliverable that could not be put back.
    """
    lost: dict[str, str] = {}
    for path, (copy, digest) in kept.items():
      now = ""
      with contextlib.suppress(Exception):
        result = await self.session.exec(self.checksum_cmd(path), 120)
        lines = (result.get("output") or "").strip().splitlines()
        now = lines[-1].strip() if lines else ""
      if now == digest:
        continue
      why = await base.put_back(
          self.session, path, copy, digest, self.checksum_cmd(path)
      )
      what = {"MISSING": "deleted", "": "may have changed"}.get(now, "changed")
      if why:
        lost[path] = copy
        await self.say(
            f"ERROR: {who} {what} {path} and it could NOT be restored ({why});"
            f" its backup stays at {copy}"
        )
      else:
        await self.say(f"WARNING: {who} {what} {path}: restored from the backup")
    if not lost:
      with contextlib.suppress(Exception):
        await self.session.exec(f"rm -rf {folder}", 30)
    return lost

  async def keep_candidate(self) -> None:
    """Backs up the deliverables before the worker is asked for another round."""
    self.candidate_backup = await self.backup_deliverables(CANDIDATE_DIR)

  async def fall_back(self, candidate: str) -> None:
    """Returns to the last complete answer after a round that could not finish:
    the deliverables as they were with it, and it as the final message."""
    await self.say("falling back to the answer from before the failed round")
    if self.candidate_backup is not None:
      await asyncio.shield(
          self.restore_deliverables(
              self.candidate_backup, CANDIDATE_DIR, "the failed round"
          )
      )
    self.session.final_message = candidate

  # -- the independent reviewer (VERIFY_ROUNDS): a fresh agy conversation

  def should_verify(self, answer: str) -> bool:
    """Returns whether an independent reviewer should check the work now.

    Needs `VERIFY_ROUNDS` left, an answer, at least `REVIEWER_MIN_LEFT_SEC` left
    (as `cc/serve.py`), and a task without MCP servers of its own (unless
    `VERIFY_WORLD=1`).
    """
    if (
        base.VERIFY_ROUNDS <= 0
        or self.verifies >= base.VERIFY_ROUNDS
        or not answer.strip()
    ):
      return False
    if self.session.mcp_servers and os.environ.get("VERIFY_WORLD") != "1":
      return False
    left = self.session.time_left()
    return left is None or left >= REVIEWER_MIN_LEFT_SEC

  async def independent_review(self, answer: str, driver: "Driver") -> str:
    """Has a fresh agy conversation check the finished work (`should_verify`).

    The reviewer gets the task, the worker's answer, the deliverable's state and
    the lint report, but not the ledger's gaps. The deliverables are backed up
    first and restored if it changed them. A reviewer that fails never fails the
    task: the worker's answer stands.

    Returns:
      The prompt to resume the worker with (its findings), or "" if its answer
      stands.
    """
    if not self.should_verify(answer):
      return ""
    ok, state = await self.deliverable_state()
    if not ok:
      return ""
    left = self.session.time_left()
    seconds = REVIEWER_SEC if left is None else min(
        REVIEWER_SEC, (left - self.finish_margin) / 2
    )
    kept = await self.backup_deliverables()
    if kept is None:
      await self.say("reviewer skipped: the deliverables could not be backed up")
      return ""
    self.verifies += 1
    await self.say(
        f"reviewer round {self.verifies} started ({int(seconds // 60)} min)"
    )
    prompt = base.VERIFIER_TASK.format(
        task=self.session.instruction,
        answer=answer,
        state=state or "(no path given in the task)",
        lint=await self.lint_report(),
    )
    report = ""
    try:
      driver.write_reviewer_agent(seconds, self.deliverables)
      run, ok, conversation, timed_out = await driver.turn(
          prompt, None, agent=REVIEWER_AGENT, worker=False,
          budget=time.monotonic() + seconds,
      )
      if timed_out and (run["tools"] or run["texts"]) and conversation:
        left = self.session.time_left()
        wait = REVIEWER_STOP_SEC if left is None else min(
            REVIEWER_STOP_SEC, left - self.finish_margin
        )
        if wait >= 10:
          await self.say("reviewer out of time: asking for its report")
          run, ok, conversation, timed_out = await driver.turn(
              base.VERIFIER_STOP, conversation, agent=REVIEWER_AGENT,
              worker=False, budget=time.monotonic() + wait,
          )
      if ok and not timed_out and run["status"] != "ERROR":
        report = run_answer(run)
      else:
        await self.say(
            f"reviewer gave no report (status {run['status']}"
            f"{', timed out' if timed_out else ''}); the worker's answer stands"
        )
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"reviewer failed: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
      lost = await asyncio.shield(self.restore_deliverables(kept))
    restore = base.restore_prompt(lost)
    if not report:
      return restore
    if len(report) < 200 and re.match(r"\W*pass\b", report, re.IGNORECASE):
      await self.say("reviewer: PASS")
      return restore
    await self.say(f"reviewer: gaps found ({len(report)} chars); resuming the worker")
    return "\n\n".join(filter(None, (restore, base.fix_prompt(report))))


def system_prompt(session: taskbridge.Session, bridge: str, apps: str) -> str:
  """Builds the agent's system prompt: the root serve.py's guidance.

  Args:
    session: The task session.
    bridge: The name of task_mcp.py's server; agy names its tools
      `mcp_<server>_<tool>`.
    apps: The guidance about the task's own MCP servers (`apps.note`).
  """
  left = session.time_left()
  minutes = "unlimited" if left is None else int(left // 60)
  template = (
      base.SYSTEM_FULL if base.PROMPT_STYLE == "full" else base.SYSTEM_BASIC
  )
  text = template.format(workdir=session.workdir, mcp=apps, minutes=minutes)
  return with_tool_names(text, bridge)


def with_tool_names(text: str, bridge: str) -> str:
  """Returns guidance `text` with agy's tool names (`mcp_<bridge>_<tool>`) and the
  container note."""
  prefix = f"mcp_{bridge}_"
  text = re.sub(
      r"\b(bash|read_file|write_file|edit_file|view_image)\b",
      lambda m: prefix + m.group(1),
      text,
  )
  return text + CONTAINER_NOTE.format(
      tools=", ".join(f"`{prefix}{t}`" for t in TASK_TOOLS)
  )


def reviewer_prompt(
    session: taskbridge.Session,
    bridge: str,
    apps: str,
    seconds: float,
    deliverables: list[str],
) -> str:
  """Builds the reviewer agent's system prompt: the root `VERIFIER_SYSTEM`.

  Same tools as the worker's, a read-only brief, and its time and step limits.
  """
  text = base.VERIFIER_SYSTEM.format(
      workdir=session.workdir,
      mcp=apps,
      minutes=int(seconds // 60),
      steps=base.VERIFY_MAX_STEPS,
  )
  text = with_tool_names(text, bridge)
  if deliverables:
    text += (
        "\n\nThe deliverables ("
        + ", ".join(deliverables)
        + ") are the engineer's: read them, never write to them. Anything you"
        " change there is undone and logged."
    )
  return text


async def configure(
    session: taskbridge.Session,
    relay: taskbridge.Relay,
    scratch: pathlib.Path,
    info: dict[str, Any] | None = None,
) -> tuple[pathlib.Path, dict[str, str]]:
  """Writes `agy`'s MCP config, agent definition and settings for one task.

  Production: into an isolated `HOME` (`scratch`), as the sample does. Dev
  (`AGY_LOCAL`): only into the temporary workspace's `.agents/` folder and a
  `--settings` file, so the user's own agy files are never touched.

  Args:
    session: Active task session.
    relay: Local HTTP relay for the task container.
    scratch: Temporary directory for this task.

    info: If given, filled with what the reviewer's agent needs later:
      `agents` (the folder of the agent definitions), `bridge` and `apps`.

  Returns:
    `(workspace, env)`: agy's working directory and the environment changes
    (`HOME` in production).
  """
  workspace = scratch / "workspace"
  workspace.mkdir()
  # task_mcp.py's server, under a name none of the task's servers has
  bridge, n = "task", 1
  taken = {re.sub(r"[^A-Za-z0-9_-]", "_", s["name"]) for s in session.mcp_servers}
  while bridge in taken:
    n += 1
    bridge = f"task{n}"
  left = session.time_left()
  mcp_env = {
      "TASK_RELAY_URL": relay.url,
      "TASK_WORKDIR": session.workdir,
      "TASK_EXEC_LIMIT": str(
          session.limits.get("exec_timeout_sec") or taskbridge.MAX_TIMEOUT_SEC
      ),
      "PYTHONUTF8": "1",
  }
  if os.environ.get("TOOL_OUTPUT_MAX"):
    mcp_env["TOOL_OUTPUT_MAX"] = os.environ["TOOL_OUTPUT_MAX"]
  if left is not None:
    mcp_env["TASK_DEADLINE_TS"] = str(time.time() + left)
    mcp_env["TASK_FINISH_MARGIN"] = str(
        min(FINISH_MARGIN_SEC, max(left, 0) / 4)
    )
  # agy gives up on a tool call after 180 s unless told otherwise (measured on
  # 1.6.1), and the command's output is lost
  call_limit = int(mcp_env["TASK_EXEC_LIMIT"]) + 60
  servers = {
      bridge: {
          "command": sys.executable,
          "args": [str(HERE / "task_mcp.py")],
          "env": mcp_env,
          "timeoutSeconds": call_limit,
          "tools": {name: {"eager": True} for name in TASK_TOOLS},
      }
  }
  app_tools: dict[str, list[dict[str, Any]]] = {}
  for server in session.mcp_servers:
    try:
      app_tools[server["name"]] = await mcp_tools(session, server["url"])
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await session.log(
          f"MCP server {server['name']}: could not list its tools ({exc})"
      )
      continue
  # agy drops what is over its budget, so what it loads directly is chosen here
  chosen = task_apps.choose(app_tools, APP_TOOL_CHARS)
  for name, tools in app_tools.items():
    await session.log(f"MCP server {name}: {len(tools)} tools, {len(chosen[name])} loaded directly")
    servers[name] = {
        "serverUrl": relay.mcp_url(name),
        "timeoutSeconds": call_limit,
        "tools": {tool: {"eager": True} for tool in chosen[name]},
    }
  if any(len(chosen[name]) < len(tools) for name, tools in app_tools.items()):
    listing = scratch / "app_tools.json"
    listing.write_text(json.dumps(app_tools), encoding="utf-8")
    mcp_env["TASK_APP_TOOLS"] = str(listing)
    servers[bridge]["tools"]["app_tool_info"] = {"eager": True}
  apps = task_apps.note(app_tools, chosen, bridge)
  if LOCAL:
    config = workspace / ".agents"
    env: dict[str, str] = {}
  else:
    home = scratch
    config = home / ".gemini" / "config"
    env = {"HOME": str(home)}
  (config / "agents").mkdir(parents=True)
  (config / "mcp_config.json").write_text(
      json.dumps({"mcpServers": servers}, indent=2)
  )
  settings = dict(SETTINGS)
  if LOCAL:  # agy 1.5 rejects enableTelemetry in --settings; that stays the user's own choice
    settings.pop("enableTelemetry")
  else:
    settings["modelProvider"] = "gemini"
    custom = custom_model()
    if custom:
      name, entry = custom
      settings["customModelsConfig"] = {"customModels": {name: entry}}
  if LOCAL:
    (scratch / "settings.json").write_text(json.dumps(settings))
  else:
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
        json.dumps(settings)
    )
  (config / "agents" / f"{WORKER_AGENT}.md").write_text(
      AGENT.format(
          name=WORKER_AGENT,
          description=AGENT_DESCRIPTIONS[WORKER_AGENT],
          prompt=system_prompt(session, bridge, apps),
      ),
      encoding="utf-8",
  )
  if info is not None:
    info.update(agents=config / "agents", bridge=bridge, apps=apps)
  return workspace, env


def agy_argv(
    prompt_args: list[str],
    conversation: str | None,
    scratch: pathlib.Path,
    agent: str = WORKER_AGENT,
) -> list[str]:
  """Builds agy's command line for one run (`agent`: the worker or the reviewer)."""
  return [
      *agy_cmd(),
      *prompt_args,
      "--agent",
      agent,
      "--model",
      model_slug(),
      "--output-format",
      "stream-json",
      "--dangerously-skip-permissions",
      *(["--settings", str(scratch / "settings.json")] if LOCAL else []),
      *(["--conversation", conversation] if conversation else []),
  ]


def agy_env(relay: taskbridge.Relay, extra: dict[str, str]) -> dict[str, str]:
  """Returns agy's environment: ours, with the relay's proxy bypass.

  In dev mode the API-key variables are dropped so agy keeps the signed-in
  account; `HOME` is never changed there.
  """
  env = dict(os.environ)
  if LOCAL:
    for name in API_ENV:
      env.pop(name, None)
  env.update(extra)
  env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
  return relay.env(env)


class Driver:
  """Runs agy turns for one task: a prompt and the resumes it needs.

  Keeps every run's parsed stream (`every`, for the token count) and the
  worker's own (`runs`, for its answer).
  """

  def __init__(
      self,
      session: taskbridge.Session,
      relay: taskbridge.Relay,
      workspace: pathlib.Path,
      extra: dict[str, str],
      scratch: pathlib.Path,
      info: dict[str, Any],
  ):
    self.session, self.relay, self.workspace = session, relay, workspace
    self.extra, self.scratch, self.info = extra, scratch, info
    self.runs: list[dict[str, Any]] = []
    self.every: list[dict[str, Any]] = []
    self.err_tail = ""
    self.trace = os.environ.get("CC_TRACE_DIR")

  def write_reviewer_agent(self, seconds: float, deliverables: list[str]) -> None:
    """Writes the reviewer's agent definition (its prompt names its time)."""
    prompt = reviewer_prompt(
        self.session, self.info["bridge"], self.info["apps"], seconds, deliverables
    )
    (self.info["agents"] / f"{REVIEWER_AGENT}.md").write_text(
        AGENT.format(
            name=REVIEWER_AGENT,
            description=AGENT_DESCRIPTIONS[REVIEWER_AGENT],
            prompt=prompt,
        ),
        encoding="utf-8",
    )

  async def turn(
      self,
      prompt: str,
      conversation: str | None,
      *,
      agent: str = WORKER_AGENT,
      worker: bool = True,
      budget: float | None = None,
  ) -> tuple[dict[str, Any], bool, str | None, bool]:
    """Runs one prompt, resuming the conversation when a run stops before its
    answer (`resume_wait`; a busy endpoint or a spent plan quota is waited out
    while the task, and `budget`, have time).

    Args:
      prompt: The prompt of the turn.
      conversation: The conversation to resume, or None for a new one.
      agent: The agent definition to run.
      worker: Whether this is the worker's turn (its runs make the final
        message); the reviewer's are only counted for tokens.
      budget: A `time.monotonic()` time by which the turn must end, or None.

    Returns:
      `(last run, whether it ended with an answer, the conversation, whether
      it was stopped for time)`.
    """
    session = self.session
    # failed and busy (rate limit, server error, offline) runs in a row without a
    # finished tool call, and the resumes after failed runs in all
    n = busy = resumes = 0
    runs = self.runs if worker else []
    while True:
      index = len(self.every)
      stream = self.scratch / f"stream{index}.jsonl"
      prompt_args, stdin = prompt_input(prompt)
      left = session.time_left()
      until = taskbridge.time_share(left, STOP_BEFORE_SEC)
      if budget is not None:
        remaining = max(budget - time.monotonic(), 1)
        until = remaining if until is None else min(until, remaining)
      stalled = timed_out = False
      try:
        stalled, timed_out, self.err_tail = await run_agy(
            agy_argv(prompt_args, conversation, self.scratch, agent),
            session,
            env=agy_env(self.relay, self.extra),
            cwd=str(self.workspace),
            stream=stream,
            stdin=stdin,
            until=until,
        )
      finally:
        parsed = read_stream(stream)
        runs.append(parsed)
        self.every.append(parsed)
        if self.trace:
          with contextlib.suppress(OSError):
            pathlib.Path(self.trace).mkdir(parents=True, exist_ok=True)
            shutil.copy(stream, pathlib.Path(self.trace) / f"agy-run{index}.jsonl")
        if worker:
          session.final_message = final_message(runs) or session.final_message
      run = runs[-1]
      conversation = run["conversation"] or conversation
      if run["tools"]:  # it got work done before it stopped
        n = busy = 0
      offline = is_offline(run, self.err_tail)
      busy_run = offline or is_busy(run)
      if offline:
        wait = min(BACKOFF_SEC * (busy + 1), BACKOFF_MAX_SEC)
      else:
        wait = resume_wait(run, stalled, busy if busy_run else n)
      left = session.time_left()
      if wait is None or timed_out:
        ended_well = (
            not timed_out
            and (run["answered"] or run["status"] != "ERROR")
            and bool(run_answer(run))
        )
        return run, ended_well, conversation, timed_out
      # resume only with at least two minutes to work before agy would be
      # stopped (and, for the reviewer, within its own time)
      if (
          (not conversation and not offline)
          or (not busy_run and (n + 1 >= MAX_RUNS or resumes >= MAX_RESUMES))
          or (is_server_error(run) and busy + 1 >= MAX_SERVER_ERRORS)
          or (left is None and busy_run and busy + 1 >= MAX_RUNS)
          or (left is not None and left < wait + STOP_BEFORE_SEC + 120)
          or (budget is not None and time.monotonic() + wait + 60 > budget)
      ):
        return run, False, conversation, False
      if busy_run:
        busy += 1
      else:
        n += 1
        resumes += 1
      why = (
          f"was silent for {STALL_SEC // 60} minutes"
          if stalled
          else f"ended without an answer (status {run['status']}, error"
          f" {str(run['error'])[:200]!r})"
      )
      await session.log(
          f"agy{'' if worker else ' reviewer'} {why}; resuming its conversation"
          f" in {wait} s"
      )
      await asyncio.sleep(wait)
      if conversation:  # else agy never started one: send the turn's prompt again
        prompt = RESUME


async def solve(session: taskbridge.Session) -> str:
  """Runs `agy` on the task and returns the final message.

  A run that stalled, lost its connection before answering, or was rate limited
  is resumed in the same conversation (`Driver.turn`). When the model answers,
  the root serve.py's finish gates may ask for more work in a follow-up turn of
  the same conversation, and with `VERIFY_ROUNDS` an independent reviewer (a
  fresh conversation) checks the answer first, its findings going to the worker
  as that follow-up. If a follow-up turn ends without an answer, the last
  complete answer and its deliverables stand.

  Args:
    session: Active task session.

  Returns:
    The final response string from `agy`, or `NO_ANSWER` if none was produced.

  Raises:
    RuntimeError: If `agy` exits with an error before using any tools or
      streaming any text.
  """
  with tempfile.TemporaryDirectory(
      prefix="agy-",
      dir=None if LOCAL else (os.environ.get("HOME") or "/tmp"),
      ignore_cleanup_errors=True,
  ) as tmp:
    scratch = pathlib.Path(tmp)
    async with task_apps.AppRelay(session) as relay:
      info: dict[str, Any] = {}
      workspace, extra = await configure(session, relay, scratch, info)
      gates = Gates(session)
      driver = Driver(session, relay, workspace, extra, scratch, info)
      await gates.setup()
      await session.log(
          f"agy: model {model_slug()}, mode {'dev (signed-in account)' if LOCAL else 'production'},"
          f" PROMPT_STYLE={base.PROMPT_STYLE}, LEDGER={int(base.LEDGER)},"
          f" REVIEW_ROUNDS={base.REVIEW_ROUNDS}, VERIFY_ROUNDS={base.VERIFY_ROUNDS}"
      )
      prompt, conversation, candidate = session.instruction, None, ""
      while True:
        _, ended_well, conversation, _ = await driver.turn(prompt, conversation)
        if not ended_well or not conversation:
          if candidate:
            await gates.fall_back(candidate)
          break
        candidate = run_answer(driver.runs[-1])
        prompt = await gates.next_prompt(candidate)
        if not prompt:
          prompt = await gates.independent_review(candidate, driver)
        if not prompt:
          prompt = await gates.final_prompt(candidate)
        if not prompt:
          break
        await gates.keep_candidate()
  runs = driver.runs
  usage = total_usage(driver.every)
  # agy's input_tokens excludes cache reads, which the protocol's input count
  # includes
  await session.usage(
      os.environ.get("MODEL_NAME") or model_base(),
      usage["input_tokens"] + usage["cache_read_tokens"],
      usage["output_tokens"],
      usage["cache_read_tokens"],
  )
  tools = sum((run["tools"] for run in driver.every), collections.Counter())
  await session.log(
      f"agy: {len(driver.every)} run(s) ({len(runs)} of the worker), last status"
      f" {runs[-1]['status']}, tools {dict(tools)}"
  )
  if (
      runs[-1]["status"] == "ERROR"
      and not tools
      and not any(run["texts"] for run in runs)
  ):
    raise RuntimeError(f"agy: {runs[-1]['error']}")
  if not tools and not any(run["texts"] for run in runs) and not final_message(runs):
    raise RuntimeError(f"agy produced nothing: {driver.err_tail or 'no output'}")
  return session.final_message or NO_ANSWER


if __name__ == "__main__":
  taskbridge.run(solve)
