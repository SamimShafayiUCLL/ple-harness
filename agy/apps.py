"""The task's own MCP apps, made usable through the Antigravity CLI (`agy`).

A task can offer hundreds of app tools (263 on one dev task). Measured on agy 1.6.1, in production mode:

- agy sends the tools marked `eager` smallest definition first, up to a budget of about 47,000 characters (name,
  description and input schema), and drops the others without a word: 160 of the 263, among them every file system tool
  and most of the mail tools. If all tools are marked eager, a dropped one cannot be called at all.
- a tool that is not marked (lazy) is listed by name and can be called with agy's `call_mcp_tool`, but its arguments are
  described in a file on agy's side, which the agent cannot open.
- a result over 10,240 bytes loses its middle, and for a lazy tool all of it, with a pointer to such a file.

So `choose` picks what is loaded directly, whole small apps first; task_mcp.py's `app_tool_info` describes the others; and
`AppRelay` saves a long result in the task container and passes on its two ends and the path.
"""

from __future__ import annotations

import json
import re
from typing import Any

import taskbridge  # on sys.path: serve.py put the root folder there

# characters of definitions loaded directly (agy's own budget is about 47,000, and it counts the harness's tools too)
DIRECT_CHARS = 40_000
# bytes of text one app result may show (agy's limit is 10,240)
RESULT_BYTES = 9_000
RESULT_DIR = "/tmp/app_results"


def tool_size(tool: dict[str, Any]) -> int:
  """Returns the size of a tool's definition the way agy ranks it."""
  schema = json.dumps(tool.get("inputSchema") or {}, separators=(",", ":"), ensure_ascii=False)
  return sum(len(str(part).encode()) for part in (tool.get("name", ""), tool.get("description") or "", schema))


def choose(servers: dict[str, list[dict[str, Any]]], budget: int = DIRECT_CHARS) -> dict[str, list[str]]:
  """Picks the tools agy loads directly, by server name.

  All of them if they fit. Else app by app, the smallest app first and in it the smallest tool first: an agent can edit
  a document with its own code, but mail or a calendar is only reachable through its few tools. The tools of one server
  belong to one app if their names start with the same word (`mail_read_email`).
  """
  apps: dict[tuple[str, str], list[tuple[int, str]]] = {}
  for server, tools in servers.items():
    for tool in tools:
      app = re.split(r"[_.\-/]", tool["name"], maxsplit=1)[0]
      apps.setdefault((server, app), []).append((tool_size(tool), tool["name"]))
  chosen: dict[str, list[str]] = {server: [] for server in servers}
  left = budget
  for (server, _), tools in sorted(apps.items(), key=lambda item: (sum(size for size, _ in item[1]), item[0])):
    for size, name in sorted(tools):
      if size <= left:
        left -= size
        chosen[server].append(name)
  return chosen


def note(servers: dict[str, list[dict[str, Any]]], chosen: dict[str, list[str]], bridge: str) -> str:
  """Returns the guidance about the task's own MCP servers ("" if there are none)."""
  if not servers:
    return ""
  listed = ", ".join(f"`{s}` ({len(tools)} tools, named mcp_{s}_<tool>)" for s, tools in servers.items())
  text = f"\n\nThe task also offers its own tools through MCP servers: {listed}."
  if any(len(chosen[s]) < len(tools) for s, tools in servers.items()):
    text += (
        " Only some of them are loaded directly. The others are listed by name under `Lazy` in <mcp_servers> and work"
        f" just as well: get their description and arguments with `mcp_{bridge}_app_tool_info` (the schema files"
        " mentioned there cannot be opened from here), then call them with `call_mcp_tool` (ServerName, ToolName,"
        " Arguments)."
    )
  return text + (
      f" A long result is saved in the task container under {RESULT_DIR}, and you are shown its beginning, its end and"
      " the path."
  )


def shorten(message: dict[str, Any], path: str) -> tuple[dict[str, Any], bytes] | None:
  """Cuts the text of a `tools/call` answer that agy would cut or withhold.

  Returns:
    The new message and the full text for `path`, or None if the answer is short enough.
  """
  result = message.get("result")
  content = result.get("content") if isinstance(result, dict) else None
  if not isinstance(content, list):
    return None
  is_text = lambda block: isinstance(block, dict) and isinstance(block.get("text"), str)  # pylint: disable=g-long-lambda
  whole = "\n".join(block["text"] for block in content if is_text(block))
  raw = whole.encode("utf-8", "replace")
  if len(raw) <= RESULT_BYTES:
    return None
  cut = RESULT_BYTES * 2 // 3
  head = raw[:cut].decode("utf-8", "ignore")
  tail = raw[cut - RESULT_BYTES :].decode("utf-8", "ignore")
  shown = (
      f"{head}\n[... {len(whole) - len(head) - len(tail)} of {len(whole)} characters cut from the middle. The whole result"
      f" is in the task container: {path} (read it in parts, or search it with grep) ...]\n{tail}"
  )
  with_lines = whole
  if whole.count("\n") < len(whole) // 2_000:  # JSON on one line is hard to read in parts or to grep
    try:
      with_lines = json.dumps(json.loads(whole), indent=1, ensure_ascii=False)
    except ValueError:
      pass
  kept = {k: v for k, v in result.items() if k != "structuredContent"}  # the same data again, uncut
  kept["content"] = [{"type": "text", "text": shown}, *(block for block in content if not is_text(block))]
  return {**message, "result": kept}, with_lines.encode("utf-8", "replace")


class AppRelay(taskbridge.Relay):
  """The kit's relay, with long app results saved in the task container instead of lost (`shorten`)."""

  def __init__(self, *args: Any, **kwargs: Any):
    super().__init__(*args, **kwargs)
    self.saved = 0

  async def _mcp(
      self, method: str, rest: str, query: str, headers: dict[str, str], body: bytes
  ) -> tuple[int, dict[str, str], bytes]:
    status, back, payload = await super()._mcp(method, rest, query, headers, body)
    if method != "POST" or status != 200 or len(payload) <= RESULT_BYTES:
      return status, back, payload
    try:
      request = json.loads(body)
    except ValueError:
      return status, back, payload
    if not isinstance(request, dict) or request.get("method") != "tools/call":
      return status, back, payload
    answer = next(
        (m for m in taskbridge.MCPClient.messages(payload.decode("utf-8", "replace")) if m.get("id") == request.get("id")),
        None,
    )
    self.saved += 1
    name = re.sub(r"[^A-Za-z0-9_-]", "_", str((request.get("params") or {}).get("name")))[:60]
    path = f"{RESULT_DIR}/{self.saved:03d}_{name}.txt"
    short = shorten(answer, path) if answer else None
    if short is None:
      return status, back, payload
    message, whole = short
    try:
      await self.session.write_file(path, whole)
    except taskbridge.TaskError as exc:
      await self.session.log(f"agy: could not save a long app result to {path}: {exc}")
      return status, back, payload
    back = {k: v for k, v in back.items() if k.lower() != "content-type"}
    return status, {**back, "Content-Type": "application/json"}, json.dumps(message).encode()
