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

"""Claude Code CLI harness: one headless `claude -p` session per task.

The CLI runs in the serve container with every built-in tool disabled. The model
works in the task container through MCP: `task_mcp.py` offers `bash`,
`read_file`, `write_file`, `edit_file` and `view_image` over `taskbridge.Relay`,
and the task's own MCP servers are proxied through the same relay. The guidance
prompt, the deliverable checks and the finish gates are the ones of the root
`serve.py` (imported as a module, not edited).

Optional environment variables: `CC_MODEL` (overrides `MODEL_NAME`), `CC_EFFORT`
(default `max`; empty for the CLI's own default), `CLAUDE_BIN` (the CLI binary),
`CC_TRACE_DIR` (save the raw stream-json events there), `CC_EXTRA_ENV` (a JSON
object of more environment for the CLI), `CC_DISABLE_BETAS` (`1` default: send no
experimental `anthropic-beta` headers), `CC_MAX_OUTPUT_TOKENS` (the CLI's own
default when unset), plus the root `serve.py`'s switches
`PROMPT_STYLE`, `LINT`, `LEDGER`, `FINAL_CHECK`, `REVIEW_ROUNDS`, `VERIFY_ROUNDS`,
`DEV_MAX_USD` and `DEV_MAX_REQUESTS`. With `VERIFY_ROUNDS` above 0 an independent
reviewer (a fresh CLI session with the root `VERIFIER_SYSTEM` prompt) checks the
finished work before the final answer and its gaps go back to the worker's
session; `VERIFY_WORLD=1` also reviews tasks that have their own MCP servers.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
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
import uuid

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
# taskbridge.py is in the folder above; this file's own folder comes first on
# sys.path, so the root serve.py is loaded by path under another name.
sys.path.insert(1, str(ROOT))
import taskbridge  # pylint: disable=g-import-not-at-top,g-bad-import-order

_spec = importlib.util.spec_from_file_location("ple_serve", ROOT / "serve.py")
base = importlib.util.module_from_spec(_spec)
sys.modules["ple_serve"] = base
_spec.loader.exec_module(base)
# what this file takes from the root serve.py: fail at once if one is renamed
for _name in (
    "SYSTEM_FULL", "MISSING_PROMPT", "VERIFY_PROMPT", "REVIEW_PROMPT",
    "FINAL_PROMPT", "LINT_SCRIPT", "deliverable_paths", "FINAL_MIN_CHARS",
    "PROMPT_STYLE", "LINT", "FINAL_CHECK", "REVIEW_ROUNDS", "VERIFY_ROUNDS",
    "VERIFY_MAX_STEPS", "VERIFIER_SYSTEM", "VERIFIER_TASK", "VERIFIER_STOP",
    "FIX_PROMPT", "LEDGER", "LEDGER_SCRIPT", "LEDGER_PATH", "fix_prompt",
    "put_back", "restore_prompt",
):
  if not hasattr(base, _name):
    raise ImportError(f"the root serve.py no longer defines {_name}")

PINNED_BIN = "/opt/harness/cc/node_modules/.bin/claude"
DEFAULT_MODEL = "claude-opus-5-5"
# Gemini 4 Neon gets no --effort: the kit's proxy then applies the model's highest level, as the
# competition's gateway does. CC_EFFORT overrides.
EFFORT = os.environ["CC_EFFORT"] if "CC_EFFORT" in os.environ else (
    "none"
    if (os.environ.get("CC_MODEL") or os.environ.get("MODEL_NAME") or "").endswith("gemini-4-neon")
    else "max"
)
# the CLI is stopped and resumed after this long without any output (longer than
# one command may run, 600 s)
STALL_SEC = int(os.environ.get("CC_STALL_SEC") or 2400)
WATCH_SEC = 5
# runs of the CLI at most, counting the first one, that a failure may use
MAX_RUNS = 4
# a rate-limited run is resumed after this long times its number, at most BACKOFF_MAX_SEC; runs
# that end on a busy endpoint (rate_limit, blocked) do not count against MAX_RUNS: they are
# resumed for as long as the task has time, since giving up leaves nothing delivered
BACKOFF_SEC = int(os.environ.get("CC_BACKOFF_SEC") or 60)
BACKOFF_MAX_SEC = int(os.environ.get("CC_BACKOFF_MAX_SEC") or 300)
BUSY_KINDS = ("rate_limit", "blocked")
# time kept for the final answer: this long, or a quarter of a short task's time
# (CC_STALL_SEC, CC_BACKOFF_SEC and CC_FINISH_MARGIN_SEC are knobs for the
# offline tests; the defaults are the real values)
FINISH_MARGIN_SEC = int(os.environ.get("CC_FINISH_MARGIN_SEC") or 180)
# longest a wrap-up run (final answer, no more work) may take
WRAP_UP_SEC = 150
KILL_GRACE_SEC = 5
# the independent reviewer: longest run, longest report-only resume, the least
# time left for a round, and where the deliverables are backed up meanwhile
REVIEWER_SEC = int(os.environ.get("CC_REVIEWER_SEC") or 30 * 60)  # test knob
REVIEWER_STOP_SEC = 180
REVIEWER_MIN_LEFT_SEC = 40 * 60
BACKUP_DIR = "/tmp/.harness_backup"
# the deliverables as they were with the last complete answer, kept while the
# worker is asked for another round
CANDIDATE_DIR = "/tmp/.harness_candidate"
# per-task dev limits (set by the dev copy's manifest; 0 = off), as in serve.py
DEV_MAX_USD = float(os.environ.get("DEV_MAX_USD") or "0")
DEV_MAX_REQUESTS = int(os.environ.get("DEV_MAX_REQUESTS") or "0")
# stop when any reported subscription window reaches this utilization (0..1)
MAX_UTILIZATION = float(os.environ.get("CC_MAX_UTILIZATION") or 0) or None
MCP_SERVER = "task"
TASK_TOOLS = ("bash", "read_file", "write_file", "edit_file", "view_image")
RESUME_PROMPT = (
    "Your previous run was interrupted. Continue the task where you left off."
)
NUDGE_PROMPT = (
    "Continue the task; when it is done, answer with your summary of the"
    " deliverables."
)
CONTAINER_NOTE = (
    "\n\nThese tools ({tools}) act inside the task container, and they are the"
    " only way to reach its files: nothing on the machine you run on is part of"
    " the task. Paths are container paths."
)
NO_ANSWER = (
    "Stopped before a final answer; the work so far is in the task container."
)

# How the CLI words what went wrong. The assistant event of an error carries an
# `error` code (authentication_failed, billing_error, rate_limit,
# invalid_request, server_error, unknown), and the result event an
# `api_error_status` (the HTTP status).
SUBSCRIPTION_LIMIT = re.compile(
    r"usage limit|hit your .{0,30}limit|limit reached|limit will reset|"
    r"resets? (?:at|in|on) |extra usage|weekly limit|5-hour limit|"
    r"session limit|out of (?:usage|credits)",
    re.IGNORECASE,
)
RATE_LIMIT = re.compile(
    r"\b429\b|rate.?limit|overloaded|\b529\b|too many requests|throttl|"
    r"resource.?exhausted|quota",
    re.IGNORECASE,
)
TRANSPORT = re.compile(
    r"ECONNRESET|ETIMEDOUT|ECONNREFUSED|EPIPE|socket hang up|network|fetch"
    r" failed|timed out|timeout|stream (?:ended|cut|closed)|connection"
    r" (?:reset|refused|closed|error)|unexpected EOF|\b50[0-4]\b|internal server"
    r" error|bad gateway|service unavailable|gateway time",
    re.IGNORECASE,
)
# An edge block page (Cloudflare and the like) is a transient block, not a
# login problem, whatever status or error code the CLI puts on it.
BLOCKED = re.compile(
    r"cloudflare|attention required|just a moment|cf-ray|<!doctype html|<html",
    re.IGNORECASE,
)
AUTH = re.compile(
    r"Failed to authenticate|authentication_failed|invalid (?:x-)?api.?key|"
    r"\b40[13]\b|not logged in|/login|auth login",
    re.IGNORECASE,
)

# Environment for the CLI process. The CLI keeps its own login when no
# ANTHROPIC_API_KEY is set (local development); the evaluator's key and gateway
# pass through untouched.
# Variables a host application (Claude Desktop) may set to name its user: the CLI
# puts that email address into the first message of the run.
IDENTITY_ENV = (
    "CLAUDE_CODE_USER_EMAIL",
    "CLAUDE_CODE_ACCOUNT_UUID",
    "CLAUDE_CODE_ORGANIZATION_UUID",
)
CLI_ENV = {
    # a silent stream is not dropped after 5 to 6 minutes (docs/models.md)
    "API_FORCE_IDLE_TIMEOUT": "0",
    # no update checks and no telemetry, error reports, surveys or other
    # traffic that is not a model call
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
    # nothing of the machine's own context or state enters the run
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
    "CLAUDE_CODE_DISABLE_FILE_CHECKPOINTING": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_DISABLE_CRON": "1",
    "CLAUDE_CODE_DISABLE_EXPLORE_PLAN_AGENTS": "1",
    "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
    # no provider-hosted tool (rejected with a 400) and no switch to another
    # model on a refusal, an overload or a missing access
    "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
    "CLAUDE_CODE_DISABLE_FAST_MODE": "1",
    "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
    "CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK": "1",
    "CLAUDE_CODE_NO_MODEL_FALLBACK": "1",
    "CLAUDE_CODE_DISABLE_LEGACY_MODEL_REMAP": "1",
    # every MCP tool's schema is sent up front: tool search is a hosted tool
    "ENABLE_TOOL_SEARCH": "false",
    # MCP: 2 minutes to start a server, 20 minutes for one call (a command runs
    # up to 10), no idle abort of a silent call, results up to 40,000 tokens
    "MCP_TIMEOUT": "120000",
    "MCP_TOOL_TIMEOUT": "1200000",
    "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": "0",
    "MAX_MCP_OUTPUT_TOKENS": "40000",
}
# Every environment variable that picks a model the CLI calls on its own.
MODEL_ENV = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_AUTO_MODE_MODEL",
    "CLAUDE_CODE_BG_CLASSIFIER_MODEL",
    "CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL",
)
ALIAS_ENV = (
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
)
# Flags of every CLI run. `--tools ""` removes all built-in tools. The empty
# `--setting-sources` and `--disable-slash-commands` keep the machine's user and
# project settings, hooks, skills, agents and plugins out of the run;
# `--strict-mcp-config` its MCP servers. `--safe-mode` would also drop the MCP
# servers this harness passes in, so it is not used.
CLI_FLAGS = (
    "-p",
    "--output-format",
    "stream-json",
    "--verbose",
    "--tools",
    "",
    "--strict-mcp-config",
    "--setting-sources",
    "",
    "--disable-slash-commands",
    "--no-chrome",
    "--dangerously-skip-permissions",
)


# The competition's fixed prices per 1M tokens (input, output, cache read) of the models the CLI
# does not know: it reports Anthropic prices for them. For these the harness prices the run itself
# from the token counts; Claude models keep the CLI's own cost.
MODEL_PRICES = {
    "gemini-4-neon": (3.0, 15.0, 0.15),
    "gemini-4-hydrogen": (1.5, 7.5, 0.075),
    "gemini-4-carbon": (4.0, 20.0, 0.2),
    "gemini-4-argon": (4.0, 20.0, 0.2),
}


def priced_cost(model: str, usage: dict[str, int]) -> float | None:
  """Returns the cost of `usage` at the competition's price for `model`, or None if it has none.

  The CLI's `input_tokens` leave out the cached reads and the cache writes (Anthropic's
  counting); a write is charged as input, as Gemini has no separate write price.
  """
  price = MODEL_PRICES.get(model.rsplit("/", 1)[-1])
  if price is None:
    return None
  p_in, p_out, p_read = price
  return (
      (usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)) * p_in
      + usage.get("cache_read_input_tokens", 0) * p_read
      + usage.get("output_tokens", 0) * p_out
  ) / 1e6


def model_name() -> str:
  """Returns the model the CLI runs: `CC_MODEL`, else `MODEL_NAME` without its prefix."""
  name = (
      os.environ.get("CC_MODEL")
      or os.environ.get("MODEL_NAME")
      or DEFAULT_MODEL
  )
  return name.rsplit("/", 1)[-1]


def is_alias(model: str) -> bool:
  """Returns whether `model` is a CLI alias (`haiku`) rather than a model id."""
  return not (model.startswith("claude-") or re.search(r"\d", model))


def claude_cmd() -> list[str]:
  """Returns the CLI's command: `CLAUDE_BIN`, the pinned install, or PATH's.

  `CLAUDE_BIN` is a path, or (for a test double) a command line such as
  `python fake_claude.py`.
  """
  value = os.environ.get("CLAUDE_BIN")
  if value:
    return [value] if os.path.exists(value) else shlex.split(value)
  if os.path.exists(PINNED_BIN):
    return [PINNED_BIN]
  return [shutil.which("claude") or "claude"]


def cli_env(env: dict[str, str], model: str) -> dict[str, str]:
  """Returns `env` with the harness's settings for the CLI process.

  Args:
    env: The base environment (the relay's, which skips proxies for the relay).
    model: The model name; every model the CLI may pick by itself is set to it.

  Returns:
    A new environment dictionary.
  """
  out = {k: v for k, v in env.items() if k not in IDENTITY_ENV}
  out.update(CLI_ENV)
  if os.environ.get("CC_DISABLE_BETAS", "1") != "0":
    out["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"
  for name in MODEL_ENV:
    out[name] = model
  if not is_alias(model):  # an alias would name itself
    for name in ALIAS_ENV:
      out[name] = model
  if os.environ.get("CC_MAX_OUTPUT_TOKENS"):
    out["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = os.environ["CC_MAX_OUTPUT_TOKENS"]
  with contextlib.suppress(ValueError):
    extra = json.loads(os.environ.get("CC_EXTRA_ENV") or "{}")
    out.update({str(k): str(v) for k, v in extra.items()})
  return out


def server_name(name: str) -> str:
  """Returns how the CLI spells an MCP server's name inside tool names."""
  return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def summarize_input(name: str, args: Any) -> str:
  """Returns the first 200 characters of a tool call's input, without contents.

  Args:
    name: The tool's name.
    args: Its input.

  Returns:
    A short text for the log; file contents and edit texts are only counted.
  """
  if not isinstance(args, dict):
    return str(args)[:200]
  shown = {}
  for key, value in args.items():
    if key in ("content", "old_text", "new_text", "data") and isinstance(
        value, str
    ):
      shown[key] = f"<{len(value)} chars>"
    else:
      shown[key] = value
  return f"{name} {json.dumps(shown, ensure_ascii=False)}"[:200]


def kill_tree(proc: asyncio.subprocess.Process) -> None:
  """Stops the CLI and every process it started, at once.

  Args:
    proc: The CLI process, started in its own process group on POSIX.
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
  """Asks the CLI to stop (SIGTERM on POSIX), then kills what is left.

  Args:
    proc: The CLI process.
  """
  if proc.returncode is None and os.name != "nt":
    with contextlib.suppress(ProcessLookupError, PermissionError):
      os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(asyncio.TimeoutError):
      await asyncio.wait_for(proc.wait(), KILL_GRACE_SEC)
  kill_tree(proc)
  with contextlib.suppress(Exception):
    await asyncio.wait_for(proc.wait(), 10)


@dataclasses.dataclass
class Run:
  """What one CLI process did: its events, its end and how it ended."""

  n: int
  role: str = "worker"  # or "reviewer": the independent review's session
  session_id: str = ""
  # the text of each assistant message with text; the last is the answer when
  # the CLI sends no result
  texts: list[str] = dataclasses.field(default_factory=list)
  answer: str = ""
  result: dict[str, Any] | None = None
  exit_code: int | None = None
  stderr_tail: list[str] = dataclasses.field(default_factory=list)
  error_code: str = ""  # the `error` of an assistant error message
  error_text: str = ""
  limit_rejected: bool = False
  stalled: bool = False
  timed_out: bool = False
  cancelled: bool = False
  stopped: str = ""  # why this harness stopped it (a dev limit)
  assistant_ids: dict[str, dict[str, Any]] = dataclasses.field(
      default_factory=dict
  )
  tools: collections.Counter = dataclasses.field(
      default_factory=collections.Counter
  )
  seen_tool_ids: set[str] = dataclasses.field(default_factory=set)
  last_output: float = dataclasses.field(default_factory=time.monotonic)

  @property
  def had_output(self) -> bool:
    """Whether the model answered or called a tool in this run."""
    return bool(self.assistant_ids)

  @property
  def is_error(self) -> bool:
    """Whether the run ended in an error."""
    if self.result is not None:
      return bool(self.result.get("is_error")) or str(
          self.result.get("subtype") or ""
      ).startswith("error")
    return not (self.exit_code == 0 and self.texts)

  def usage(self) -> dict[str, int]:
    """Returns the run's token usage: the result's, else the sum of its calls."""
    if self.result and isinstance(self.result.get("usage"), dict):
      source = [self.result["usage"]]
    else:
      source = list(self.assistant_ids.values())
    total = collections.Counter()
    for usage in source:
      for key in (
          "input_tokens",
          "output_tokens",
          "cache_creation_input_tokens",
          "cache_read_input_tokens",
      ):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
          total[key] += value
    return dict(total)


class Harness:
  """One task: runs the CLI, resumes it, and applies the finish gates."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.model = model_name()
    self.api_key_login = bool(os.environ.get("ANTHROPIC_API_KEY"))
    self.runs: list[Run] = []
    self.cli_session = ""
    self.has_history = False
    self.scratch = pathlib.Path()
    self.mcp_config = pathlib.Path()
    self.allowed: list[str] = []
    self.system_prompt = ""
    self.relay_env: dict[str, str] = {}
    self.trace = None
    self.cost = 0.0
    self.priced_cost = 0.0  # the runs' cost at MODEL_PRICES, for models the CLI cannot price
    self.session_costs: dict[str, float] = {}  # CLI session id -> cost so far
    self.requests = 0
    self.turns = 0
    self.tokens = collections.Counter()
    self.tools = collections.Counter()
    # gates, as in the root serve.py
    self.deliverables: list[str] = []
    self.reviews = 0
    self.verifies = 0
    self.mcp_note = ""
    self.tool_prefix = f"mcp__{MCP_SERVER}__"
    self.final_asked = False
    self.candidate = ""  # the last complete worker answer
    self.candidate_backup: dict[str, tuple[str, str]] | None = None
    self.total_time: float | None = None
    self.finish_margin = float(FINISH_MARGIN_SEC)
    self.end_reason = "done"
    self.rate_limit: dict[str, Any] = {}
    self.rl_logged_status = ""
    self.rl_logged_util: float | None = None
    self.util_capped = False

  # -- logging

  async def say(self, text: str) -> None:
    """Prints a line to stderr and sends it to the evaluator's log."""
    print(f"cc: {text}", file=sys.stderr, flush=True)
    await self.session.log(f"cc: {text}"[:2000])

  # -- setup

  async def configure(self, relay: taskbridge.Relay) -> None:
    """Writes the MCP config and builds the system prompt for the task."""
    session = self.session
    taken = {server_name(s.get("name", "")) for s in session.mcp_servers}
    bridge, n = MCP_SERVER, 1
    while bridge in taken:
      n += 1
      bridge = f"{MCP_SERVER}{n}"
    left = session.time_left()
    env = {
        "TASK_RELAY_URL": relay.url,
        "TASK_WORKDIR": session.workdir,
        "TASK_EXEC_LIMIT": str(
            session.limits.get("exec_timeout_sec") or taskbridge.MAX_TIMEOUT_SEC
        ),
        "PYTHONUTF8": "1",
    }
    if left is not None:
      env["TASK_DEADLINE_TS"] = str(time.time() + left)
      env["TASK_FINISH_MARGIN"] = str(self.finish_margin)
    servers: dict[str, Any] = {
        bridge: {
            "type": "stdio",
            "command": sys.executable,
            "args": [str(HERE / "task_mcp.py")],
            "env": env,
        }
    }
    apps = []
    for spec in session.mcp_servers:
      name = spec.get("name")
      if not name:
        continue
      servers[server_name(name)] = {
          "type": "http",
          "url": relay.mcp_url(name),
      }
      apps.append(
          f"{server_name(name)} (tools named mcp__{server_name(name)}__<tool>)"
      )
    self.allowed = [f"mcp__{server_name(k)}" for k in servers]
    self.mcp_config.write_text(json.dumps({"mcpServers": servers}, indent=2))
    prefix = f"mcp__{bridge}__"
    self.tool_prefix = prefix
    mcp_note = (
        "\n\nThe task also offers its own tools through MCP servers: "
        + ", ".join(apps)
        + "."
        if apps
        else ""
    )
    self.mcp_note = mcp_note
    minutes = "unlimited" if left is None else int(left // 60)
    text = base.SYSTEM_FULL.format(
        workdir=session.workdir, mcp=mcp_note, minutes=minutes
    )
    self.system_prompt = (
        self.with_tool_names(text) if base.PROMPT_STYLE == "full" else ""
    )

  def with_tool_names(self, text: str) -> str:
    """Returns guidance `text` with the MCP tool names and the container note."""
    text = re.sub(
        r"\b(bash|read_file|write_file|edit_file)\b",
        lambda m: self.tool_prefix + m.group(1),
        text,
    )
    return text + CONTAINER_NOTE.format(
        tools=", ".join(f"`{self.tool_prefix}{t}`" for t in TASK_TOOLS)
    )

  def argv(
      self,
      resume: bool,
      budget_usd: float | None,
      session_id: str = "",
      system: str | None = None,
  ) -> list[str]:
    """Builds the CLI's command line for one run (the prompt goes on stdin).

    Args:
      resume: Whether to `--resume` the session, rather than start it.
      budget_usd: The `--max-budget-usd` to pass, or `None`.
      session_id: The CLI session; the worker's by default.
      system: The text for `--append-system-prompt`; the worker's by default.
    """
    session_id = session_id or self.cli_session
    system = self.system_prompt if system is None else system
    args = [
        *claude_cmd(),
        *CLI_FLAGS,
        "--model",
        self.model,
        "--mcp-config",
        str(self.mcp_config),
        "--allowedTools",
        ",".join(self.allowed),
    ]
    if EFFORT and EFFORT.lower() != "none":
      args += ["--effort", EFFORT]
    if system:
      args += ["--append-system-prompt", system]
    if budget_usd is not None:
      args += ["--max-budget-usd", f"{max(budget_usd, 0.01):.2f}"]
    if resume:
      args += ["--resume", session_id]
    else:
      args += ["--session-id", session_id]
    return args

  # -- one CLI run

  async def on_event(self, run: Run, event: dict[str, Any]) -> None:
    """Records one stream-json event and logs what is worth a line."""
    kind = event.get("type")
    if event.get("session_id"):
      run.session_id = str(event["session_id"])
    if kind == "system":
      sub = event.get("subtype")
      if sub == "init":
        servers = {
            s.get("name"): s.get("status")
            for s in event.get("mcp_servers") or []
            if isinstance(s, dict)
        }
        await self.say(
            f"run {run.n} started{self.tag(run)}: model {event.get('model')}, "
            f"{len(event.get('tools') or [])} tools, MCP {servers}"
        )
        failed = [n for n, s in servers.items() if s != "connected"]
        if failed:
          await self.say(f"MCP server(s) not connected: {failed}")
      elif sub == "api_retry":
        await self.say(
            f"API retry {event.get('attempt')}/{event.get('max_retries')}"
            f" after status {event.get('error_status')}"
            f" ({str(event.get('error'))[:100]})"
        )
      elif sub == "compact_boundary":
        await self.say("the CLI compacted the conversation")
    elif kind == "rate_limit_event":
      await self.on_rate_limit(run, event.get("rate_limit_info") or {})
    elif kind == "assistant":
      await self.on_assistant(run, event)
    elif kind == "user":
      content = (event.get("message") or {}).get("content")
      for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("is_error"):
          await self.say(f"a tool call failed: {str(block.get('content'))[:200]}")
    elif kind == "result":
      run.result = event

  async def on_rate_limit(self, run: Run, info: dict[str, Any]) -> None:
    """Tracks a `rate_limit_event`: logs changes, applies CC_MAX_UTILIZATION."""
    status = str(info.get("status") or "")
    windows = {}
    raw = info.get("unifiedWindows")
    for name, w in (raw.items() if isinstance(raw, dict) else []):
      u = w.get("utilization") if isinstance(w, dict) else None
      if isinstance(u, (int, float)) and not isinstance(u, bool):
        windows[str(name)] = float(u)
    util = info.get("utilization")
    util = float(util) if isinstance(util, (int, float)) and not isinstance(util, bool) else None
    self.rate_limit = {
        "status": status, "rateLimitType": info.get("rateLimitType"),
        "utilization": util, "resetsAt": info.get("resetsAt"),
        "unifiedWindows": windows,
    }
    seen = [u for u in [util, *windows.values()] if u is not None]
    top = max(seen) if seen else None
    if status != self.rl_logged_status or (
        top is not None
        and (self.rl_logged_util is None or abs(top - self.rl_logged_util) >= 0.01 - 1e-9)
    ):
      self.rl_logged_status, self.rl_logged_util = status, top
      await self.say(
          f"rate limit status {status} ({info.get('rateLimitType')}),"
          f" utilization {util}, windows {windows}, resets {info.get('resetsAt')}"
      )
    if status == "rejected":
      run.limit_rejected = True
    if MAX_UTILIZATION is not None and top is not None and top >= MAX_UTILIZATION:
      if not self.util_capped:
        await self.say(
            f"utilization {top:.2f} reached CC_MAX_UTILIZATION {MAX_UTILIZATION}: stopping"
        )
      self.util_capped = True
      run.stopped = run.stopped or f"utilization {top:.2f} reached the cap {MAX_UTILIZATION}"

  async def on_assistant(self, run: Run, event: dict[str, Any]) -> None:
    """Handles an assistant event: usage, tool calls, text and API errors."""
    message = event.get("message") or {}
    blocks = message.get("content")
    text = "".join(
        b.get("text", "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip() if isinstance(blocks, list) else ""
    if event.get("error") or message.get("model") == "<synthetic>":
      # the CLI's own message about an API error, not the model's
      run.error_code = str(event.get("error") or "unknown")
      run.error_text = text
      await self.say(f"API error {run.error_code}: {text[:300]}")
      return
    mid = str(message.get("id") or "")
    if mid and mid not in run.assistant_ids:
      self.requests += 1
      if DEV_MAX_REQUESTS and self.requests >= DEV_MAX_REQUESTS and not run.stopped:
        run.stopped = f"the dev limit of {DEV_MAX_REQUESTS} model calls is reached"
    if mid and isinstance(message.get("usage"), dict):
      run.assistant_ids[mid] = message["usage"]
    for block in blocks if isinstance(blocks, list) else []:
      if not isinstance(block, dict) or block.get("type") != "tool_use":
        continue
      if block.get("id") in run.seen_tool_ids:
        continue
      run.seen_tool_ids.add(block.get("id"))
      name = str(block.get("name") or "?")
      run.tools[name] += 1
      await self.say(
          "tool " + summarize_input(name.removeprefix("mcp__"), block.get("input"))
      )
    if text:
      run.texts.append(text)
      # the reviewer's text is never the task's answer, and once a complete
      # answer exists a later round's streamed text does not replace it
      if run.role == "worker" and not self.candidate:
        self.session.final_message = text

  @staticmethod
  def tag(run: Run) -> str:
    """Returns " (reviewer)" for the independent reviewer's runs, else ""."""
    return "" if run.role == "worker" else f" ({run.role})"

  async def drive(
      self,
      prompt: str,
      until: float | None,
      resume: bool,
      role: str = "worker",
      session_id: str = "",
      system: str | None = None,
  ) -> Run:
    """Runs the CLI once on `prompt` and returns what happened.

    A reviewer run uses a session of its own and leaves the worker's session id,
    history flag and final message alone.

    Args:
      prompt: The user message (the task, a gate's prompt or a wrap-up).
      until: The `time.monotonic()` time the run must end by, or `None`.
      resume: Whether to resume the conversation, rather than start it.
      role: `worker` or `reviewer`.
      session_id: The reviewer's session (new, or the one to resume).
      system: The reviewer's `--append-system-prompt` text.

    Returns:
      The run, with its events, end state and why it stopped.
    """
    worker = role == "worker"
    if worker:
      resume = resume and self.has_history
      if not resume:  # a start never reuses an id: the CLI refuses a used one
        self.cli_session = str(uuid.uuid4())
      session_id = self.cli_session
    run = Run(n=len(self.runs) + 1, role=role, session_id=session_id)
    self.runs.append(run)
    budget = None
    if DEV_MAX_USD > 0:
      budget = DEV_MAX_USD - self.cost
    argv = self.argv(resume, budget, session_id, system)
    await self.say(
        f"run {run.n}{self.tag(run)}: {'resume' if resume else 'start'}"
        f" (until {'none' if until is None else f'{until - time.monotonic():.0f} s'})"
    )
    env = cli_env(self.relay_env, self.model)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        cwd=str(self.scratch / "cwd"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name != "nt",
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        ),
    )
    if self.trace:
      self.trace.write(json.dumps({"type": "harness", "run": run.n,
                                   "resume": resume, "role": role,
                                   "session": session_id, "prompt": prompt[:2000]}) + "\n")

    async def feed():
      with contextlib.suppress(ConnectionError, OSError):
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()

    async def pump_out():
      async for line in taskbridge.lines(proc.stdout):
        run.last_output = time.monotonic()
        if self.trace:
          self.trace.write(line.decode("utf-8", "replace") + "\n")
          self.trace.flush()
        try:
          event = json.loads(line)
        except ValueError:
          continue
        if isinstance(event, dict):
          with contextlib.suppress(Exception):
            await self.on_event(run, event)

    async def pump_err():
      async for line in taskbridge.lines(proc.stderr):
        run.last_output = time.monotonic()
        text = line.decode("utf-8", "replace").rstrip()
        if text:
          run.stderr_tail = (run.stderr_tail + [text[:500]])[-20:]
          print(f"claude: {text}", file=sys.stderr, flush=True)

    aborted = False
    pumps = asyncio.gather(pump_out(), pump_err(), feed())
    exited = asyncio.ensure_future(proc.wait())
    cancelled = asyncio.ensure_future(self.session.cancelled.wait())
    try:
      while True:
        done, _ = await asyncio.wait(
            {exited, cancelled}, timeout=WATCH_SEC,
            return_when=asyncio.FIRST_COMPLETED,
        )
        now = time.monotonic()
        if exited in done:
          break
        if cancelled in done:
          run.cancelled = True
        elif run.stopped:
          pass
        elif until is not None and now >= until:
          run.timed_out = True
        elif now - run.last_output > STALL_SEC:
          run.stalled = True
        else:
          continue
        break
    except asyncio.CancelledError:  # the evaluator cancelled the whole task
      run.cancelled = aborted = True
      raise
    finally:
      cancelled.cancel()
      if proc.returncode is None:
        if run.cancelled:
          kill_tree(proc)  # the evaluator closes the socket soon
        else:
          await asyncio.shield(stop_tree(proc))
      if not run.cancelled:
        with contextlib.suppress(Exception):
          await asyncio.wait_for(asyncio.shield(pumps), 10)
      kill_tree(proc)  # whatever the CLI left behind, on every exit path
      if aborted:  # no code below this block runs
        run.exit_code = proc.returncode
        await self.account(run)
    run.exit_code = proc.returncode
    if run.result:
      text = str(run.result.get("result") or "").strip()
      if not run.is_error and text:
        run.answer = text
        if worker:
          self.session.final_message = text
    if not run.answer and run.texts and not run.is_error:
      run.answer = run.texts[-1]
    if run.had_output and worker:
      self.has_history = True
      self.cli_session = run.session_id or self.cli_session
    await self.account(run)
    return run

  async def account(self, run: Run) -> None:
    """Adds a run's usage to the totals and reports it to the evaluator."""
    usage = run.usage()
    result = run.result or {}
    # A resumed run reports the cost of its whole CLI session so far, so keep
    # the highest value per session and add the sessions up.
    key = run.session_id or self.cli_session or f"run-{run.n}"
    self.session_costs[key] = max(
        self.session_costs.get(key, 0.0),
        float(result.get("total_cost_usd") or 0),
    )
    own = priced_cost(self.model, usage)
    if own is not None:  # a model the CLI cannot price: count tokens at the fixed prices
      self.priced_cost += own
      self.cost = self.priced_cost
    else:
      self.cost = sum(self.session_costs.values())
    self.turns += int(result.get("num_turns") or 0)
    self.tokens.update(usage)
    self.tools.update(run.tools)
    cache_read = usage.get("cache_read_input_tokens", 0)
    await self.session.usage(
        self.model,
        usage.get("input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
        + cache_read,
        usage.get("output_tokens", 0),
        cache_read,
    )
    await self.say(
        f"run {run.n}{self.tag(run)} ended: exit {run.exit_code}"
        f"{', cancelled' if run.cancelled else ''}"
        f"{', hit its deadline' if run.timed_out else ''}"
        f"{', stalled' if run.stalled else ''}"
        f"{', stopped: ' + run.stopped if run.stopped else ''}; "
        f"turns {result.get('num_turns')}, tools {dict(run.tools)}, "
        f"cost ${float(result.get('total_cost_usd') or 0):.4f}"
        + (f" (CLI's figure; priced ${own:.4f})" if own is not None else "")
    )

  def classify(self, run: Run) -> str:
    """Names what ended a run that did not end well.

    Returns:
      `ok`, `subscription_limit`, `auth`, `blocked`, `bad_request`,
      `rate_limit`, `transport` or `error`. `blocked` is a transient edge block
      (a Cloudflare page, whatever its status), or an auth-type error in a task
      that already had successful model calls; it is retried. `auth` is only
      an auth-type error at the start, which is fatal.
    """
    if not run.is_error:
      return "ok"
    result = run.result or {}
    text = " ".join([
        run.error_text,
        str(result.get("result") or "") if result.get("is_error") else "",
        "\n".join(run.stderr_tail[-5:]) if run.result is None else "",
    ])
    status = result.get("api_error_status")
    status = status if isinstance(status, int) else 0
    code = run.error_code
    # a refused request (400) is never retried, whatever its body looks like:
    # each one counts against the score
    refused = code == "invalid_request" or status == 400
    if BLOCKED.search(text) and not refused:
      return "blocked"
    if code == "authentication_failed" or status in (401, 403) or AUTH.search(text):
      return "blocked" if self.requests > 0 else "auth"
    limited = code in ("rate_limit", "billing_error") or status == 429
    if not self.api_key_login and (
        run.limit_rejected or (limited and SUBSCRIPTION_LIMIT.search(text))
    ):
      return "subscription_limit"
    if limited or status == 529 or RATE_LIMIT.search(text):
      return "rate_limit"
    if code == "invalid_request" or status == 400:
      return "bad_request"
    if code == "server_error" or status >= 500 or TRANSPORT.search(text):
      return "transport"
    return "error"

  # -- the finish gates (the root serve.py's, applied between CLI runs)

  async def deliverable_state(self) -> tuple[bool, str]:
    """Lists each deliverable the task names, with a zip's contents.

    Returns:
      (whether every deliverable exists and is non-empty, a short report).
    """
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
    """Runs the lint script in the task container on the deliverables.

    Returns:
      The script's findings ("" when clean), or None if it could not run.
    """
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
    """Returns the ledger's gaps for the worker's review prompt ("" if none).

    Only the worker sees it; the independent reviewer checks from sources.
    """
    if not base.LEDGER:
      return ""
    try:
      result = await self.session.exec(
          f"python3 {base.LEDGER_PATH} gaps --if-entries",
          60,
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

  async def before_finish(self) -> str:
    """Returns a prompt to keep working, or "" when the run may end.

    A missing deliverable always gets another round (while time allows); a
    complete one gets REVIEW_ROUNDS review rounds when over a third of the
    task's time is left.
    """
    if not self.time_for_more():
      return ""
    left = self.session.time_left()
    ok, state = await self.deliverable_state()
    if not ok:
      if self.reviews >= base.REVIEW_ROUNDS + 3:
        return ""
      self.reviews += 1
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

  # -- the independent reviewer (VERIFY_ROUNDS): a fresh session, not the worker's

  def should_verify(self, answer: str) -> bool:
    """Returns whether an independent reviewer should check the work now.

    Needs VERIFY_ROUNDS left, an answer, no stop for the dev budget or the
    utilization cap, at least 40 minutes left, and a task without MCP servers of
    its own (unless VERIFY_WORLD=1).
    """
    if (
        base.VERIFY_ROUNDS <= 0
        or self.verifies >= base.VERIFY_ROUNDS
        or not answer.strip()
        or self.util_capped
        or (DEV_MAX_USD > 0 and self.cost >= DEV_MAX_USD)
    ):
      return False
    if self.session.mcp_servers and os.environ.get("VERIFY_WORLD") != "1":
      return False
    left = self.session.time_left()
    return left is None or left >= REVIEWER_MIN_LEFT_SEC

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
      {path: (backup path, checksum)}, or None if a copy failed.
    """
    kept: dict[str, tuple[str, str]] = {}
    try:
      await self.session.exec(
          f"rm -rf {folder} && mkdir -p {folder}", 30
      )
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
        await self.say(f"{who} {what} {path}: restored from the backup")
    if not lost:
      with contextlib.suppress(Exception):
        await self.session.exec(f"rm -rf {folder}", 30)
    return lost

  def reviewer_system(self, seconds: float) -> str:
    """Returns the reviewer's `--append-system-prompt` (instead of the worker's)."""
    return self.with_tool_names(
        base.VERIFIER_SYSTEM.format(
            workdir=self.session.workdir,
            mcp=self.mcp_note,
            minutes=int(seconds // 60),
            steps=base.VERIFY_MAX_STEPS,
        )
    )

  @staticmethod
  def good_report(run: Run) -> bool:
    """Whether a reviewer run ended cleanly with a report."""
    return bool(
        run.answer
        and not run.is_error
        and not (run.stopped or run.timed_out or run.stalled or run.cancelled)
    )

  async def independent_review(self, answer: str) -> tuple[str, bool]:
    """Has a fresh CLI session check the finished work (see `should_verify`).

    The reviewer gets the task, the worker's answer, the deliverable's state and
    the lint report; its own session, system prompt and tools. The deliverables
    are backed up first and restored if it changed them. A reviewer that fails
    never fails the task: the worker's answer stands.

    Args:
      answer: The worker's answer.

    Returns:
      (the prompt to resume the worker with, or "" if its answer stands; whether
      the task must end now, with the worker's answer).
    """
    if not self.should_verify(answer):
      return "", False
    ok, state = await self.deliverable_state()
    if not ok:
      return "", False
    left = self.session.time_left()
    seconds = REVIEWER_SEC if left is None else min(
        REVIEWER_SEC, (left - self.finish_margin) / 2
    )
    kept = await self.backup_deliverables()
    if kept is None:
      await self.say("reviewer skipped: the deliverables could not be backed up")
      return "", False
    self.verifies += 1
    await self.say(
        f"reviewer round {self.verifies} started ({int(seconds // 60)} min)"
    )
    sid, system = str(uuid.uuid4()), self.reviewer_system(seconds)
    prompt = base.VERIFIER_TASK.format(
        task=self.session.instruction,
        answer=answer,
        state=state or "(no path given in the task)",
        lint=await self.lint_report(),
    )
    report, stop = "", False
    try:
      run = await self.drive(
          prompt, time.monotonic() + seconds, False, "reviewer", sid, system
      )
      runs = [run]
      if run.timed_out and run.had_output and not run.cancelled:
        left = self.session.time_left()
        wait = REVIEWER_STOP_SEC if left is None else min(
            REVIEWER_STOP_SEC, left - self.finish_margin
        )
        if wait >= 10:
          await self.say("reviewer out of time: asking for its report")
          run = await self.drive(
              base.VERIFIER_STOP, time.monotonic() + wait, True, "reviewer",
              sid, system,
          )
          runs.append(run)
      if any(r.cancelled for r in runs):
        self.end_reason, stop = "cancelled", True
      elif self.util_capped:
        self.end_reason, stop = "utilization_cap", True
      elif any(
          r.stopped
          or str((r.result or {}).get("subtype")) == "error_max_budget_usd"
          for r in runs
      ):
        self.end_reason, stop = "budget", True
      elif self.good_report(run):
        report = run.answer.strip()
      else:
        await self.say(
            f"reviewer gave no report ({self.classify(run)}"
            f"{', timed out' if run.timed_out else ''}"
            f"{', stalled' if run.stalled else ''}); the worker's answer stands"
        )
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.say(f"reviewer failed: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
      lost = await asyncio.shield(self.restore_deliverables(kept))
    if stop:
      await self.say(f"reviewer round ended the task early: {self.end_reason}")
      return "", True
    restore = base.restore_prompt(lost)
    if not report:
      return restore, False
    if len(report) < 200 and re.match(r"\W*pass\b", report, re.IGNORECASE):
      await self.say("reviewer: PASS")
      return restore, False
    await self.say(f"reviewer: gaps found ({len(report)} chars); resuming the worker")
    return "\n\n".join(filter(None, (restore, base.fix_prompt(report)))), False

  # -- the whole task

  def deadline(self) -> float | None:
    """Returns when a work run must end (the margin for the answer is kept)."""
    left = self.session.time_left()
    share = taskbridge.time_share(left, FINISH_MARGIN_SEC)
    return None if share is None else time.monotonic() + share

  async def wrap_up(self, why: str) -> Run | None:
    """Resumes the conversation once, for a final answer and no more work.

    Returns:
      The wrap-up run, or None if there was no time or no conversation.
    """
    left = self.session.time_left()
    seconds = WRAP_UP_SEC if left is None else min(WRAP_UP_SEC, left - 10)
    if not self.has_history or seconds < 10:
      return None
    prompt = (
        f"{why} Stop working now and answer with your final summary: what you"
        " delivered, where, and the key results. Do not call any tool."
    )
    await self.say(f"wrap-up run: {why}")
    # no tools off switch: a conversation that holds tool calls needs the tool
    # definitions on resume, so the run is only short and told not to work
    return await self.drive(prompt, time.monotonic() + seconds, True)

  async def keep_candidate(self) -> None:
    """Backs up the deliverables before the worker is asked for another round."""
    self.candidate_backup = await self.backup_deliverables(CANDIDATE_DIR)

  async def fall_back(self) -> bool:
    """Returns to the candidate answer after a round that could not finish.

    Puts the deliverables back as they were with the candidate (if they were
    backed up) and makes the candidate the final message.

    Returns:
      Whether there was a candidate to fall back to.
    """
    if not self.candidate:
      return False
    await self.say("falling back to the answer from before the failed round")
    if self.candidate_backup is not None:
      await asyncio.shield(
          self.restore_deliverables(
              self.candidate_backup, CANDIDATE_DIR, "the failed round"
          )
      )
    self.session.final_message = self.candidate
    return True

  async def work(self) -> None:
    """Runs the CLI until the task is answered, stopped or out of time."""
    session = self.session
    left = session.time_left()
    self.total_time = left
    self.finish_margin = (
        float(FINISH_MARGIN_SEC) if left is None else min(FINISH_MARGIN_SEC, max(left, 0) / 4)
    )
    self.deliverables = list(
        base.deliverable_paths(session.instruction or "", session.workdir)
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
    prompt, failures, busy, empty = session.instruction, 0, 0, 0
    while True:
      run = await self.drive(prompt, self.deadline(), self.has_history)
      if run.cancelled:
        self.end_reason = "cancelled"
        return
      kind = self.classify(run)
      if kind == "ok" and not run.stopped and not run.timed_out and not run.stalled:
        failures = busy = 0
        if not run.answer:
          empty += 1
          if empty > 2:
            return
          prompt = NUDGE_PROMPT
          continue
        empty = 0
        self.candidate = run.answer
        gate = await self.before_finish()
        if gate:
          await self.keep_candidate()
          prompt = gate
          continue
        fix, stop = await self.independent_review(run.answer)
        if stop:
          return
        if fix:  # the worker's next answer is the candidate final answer
          await self.keep_candidate()
          prompt = fix
          continue
        text = run.answer
        if (
            base.FINAL_CHECK
            and not self.final_asked
            and len(text) < base.FINAL_MIN_CHARS
            and self.time_for_more()
        ):
          self.final_asked = True
          await self.say("asking for the complete final answer")
          await self.keep_candidate()
          prompt = base.FINAL_PROMPT
          continue
        return
      if self.util_capped:
        # the owner's subscription is protected: no wrap-up run, the last
        # answer stays the final message
        self.end_reason = "utilization_cap"
        await self.say(run.stopped or "stopped at the utilization cap")
        await self.fall_back()
        return
      if run.stopped or (
          run.result
          and str(run.result.get("subtype")) == "error_max_budget_usd"
      ):
        self.end_reason = "budget"
        await self.say(run.stopped or "the dev budget for this task is used up")
        await self.finish_wrapped(
            await self.wrap_up("The dev budget for this task is used up.")
        )
        return
      if run.timed_out:
        self.end_reason = "time"
        await self.finish_wrapped(await self.wrap_up("Time is almost up."))
        return
      if kind in ("subscription_limit", "auth", "bad_request"):
        self.end_reason = {
            "subscription_limit": "subscription_limit",
            "auth": "auth_error",
            "bad_request": "api_error",
        }[kind]
        if await self.fall_back():
          return
        raise RuntimeError(self.stop_message(run, kind))
      # stalled, or a failure worth another try: resume the conversation
      if kind in BUSY_KINDS and not run.stalled:
        busy += 1
      else:
        failures += 1
      why = (
          f"was silent for {STALL_SEC // 60} minutes"
          if run.stalled
          else f"ended on {kind}: {(run.error_text or ' '.join(run.stderr_tail[-3:]))[:200]!r}"
      )
      wait = min(BACKOFF_SEC * busy, BACKOFF_MAX_SEC) if kind in BUSY_KINDS else 0
      left = session.time_left()
      if (
          failures >= MAX_RUNS
          or (left is not None and left < wait + self.finish_margin + 120)
      ):
        self.end_reason = "api_error" if not run.stalled else "stalled"
        await self.say(f"giving up after {failures + busy} failed run(s): the CLI {why}")
        if await self.fall_back():
          return
        if not session.final_message:
          raise RuntimeError(f"claude CLI {why}")
        return
      await self.say(f"the CLI {why}; resuming in {wait} s")
      await asyncio.sleep(wait)
      prompt = RESUME_PROMPT if self.has_history else session.instruction

  async def finish_wrapped(self, run: Run | None) -> None:
    """Falls back to the candidate unless the wrap-up run gave a new answer."""
    if run is not None and (run.cancelled or self.answered(run)):
      return
    await self.fall_back()

  def answered(self, run: Run) -> bool:
    """Whether a run ended well with an answer."""
    return bool(
        run.answer
        and self.classify(run) == "ok"
        and not (run.stopped or run.timed_out or run.stalled)
    )

  def stop_message(self, run: Run, kind: str) -> str:
    """Returns the error text for a run that cannot be retried."""
    detail = (run.error_text or " ".join(run.stderr_tail[-3:]))[:300]
    if kind == "subscription_limit":
      return (
          "the Claude subscription's usage limit was reached, so the trial"
          f" stops with what exists: {detail}"
      )
    if kind == "auth":
      return (
          "the claude CLI is not authorised (not logged in, or the key is not"
          f" valid for the model): {detail}"
      )
    return f"the model API refused the request (not retried): {detail}"

  async def solve(self) -> str:
    """Runs the whole task and returns the final message."""
    session = self.session
    await self.say(
        f"task: workdir {session.workdir}, model {self.model}, effort"
        f" {EFFORT or 'default'}, {len(session.mcp_servers)} MCP server(s),"
        f" PROMPT_STYLE={base.PROMPT_STYLE}, REVIEW_ROUNDS={base.REVIEW_ROUNDS},"
        f" VERIFY_ROUNDS={base.VERIFY_ROUNDS}"
    )
    self.scratch = pathlib.Path(tempfile.mkdtemp(prefix="cc-"))
    (self.scratch / "cwd").mkdir()
    self.mcp_config = self.scratch / "mcp.json"
    self.cli_session = str(uuid.uuid4())
    trace_dir = os.environ.get("CC_TRACE_DIR")
    if trace_dir:
      pathlib.Path(trace_dir).mkdir(parents=True, exist_ok=True)
      self.trace = open(
          pathlib.Path(trace_dir) / "stream.jsonl", "a", encoding="utf-8"
      )
    started = time.monotonic()
    try:
      async with taskbridge.Relay(session) as relay:
        self.relay_env = relay.env(dict(os.environ))
        left = session.time_left()
        self.finish_margin = (
            float(FINISH_MARGIN_SEC) if left is None
            else min(FINISH_MARGIN_SEC, max(left, 0) / 4)
        )
        await self.configure(relay)
        await self.work()
    finally:
      if self.trace:
        self.trace.close()
      shutil.rmtree(self.scratch, ignore_errors=True)
      await self.summary(time.monotonic() - started)
    return session.final_message or NO_ANSWER

  async def summary(self, seconds: float) -> None:
    """Logs the totals of the task and how it ended."""
    totals = {
        "model": self.model,
        "runs": len(self.runs),
        "turns": self.turns,
        "model_calls": self.requests,
        "tokens": dict(self.tokens),
        "cost_usd": round(self.cost, 4),
        "tools": dict(self.tools),
        "seconds": round(seconds),
    }
    if self.rate_limit:
      totals["rate_limit"] = self.rate_limit
    await self.say("totals " + json.dumps(totals))
    await self.say(f"end reason={self.end_reason}")


async def solve(session: taskbridge.Session) -> str:
  """Runs the Claude Code CLI on `session` and returns the final answer."""
  return await Harness(session).solve()


if __name__ == "__main__":
  taskbridge.run(solve)
