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

"""Stdio MCP server exposing the task container to the Antigravity CLI (`agy`).

Modified from the kit's agy-gemini sample (via cc/task_mcp.py): tools are named as the
guidance prompt of the root serve.py names them (`bash`, `view_image`), with the time left
after each result.

The CLI runs in the serve container with its built-in tools disabled. These MCP
tools (`bash`, `read_file`, `write_file`, `edit_file`, `view_image`) act in the
task container over `TASK_RELAY_URL` (`taskbridge.Relay`). Environment:
`TASK_RELAY_URL` (required), `TASK_WORKDIR`, `TASK_EXEC_LIMIT` (seconds, default
600), `TASK_DEADLINE_TS` (epoch seconds; results then end with the minutes
left), `TASK_FINISH_MARGIN` (seconds kept for the final answer) and
`TASK_APP_TOOLS` (a file; adds the tool `app_tool_info`, see apps.py).
"""

from __future__ import annotations

import base64
from concurrent import futures
import difflib
import io
import json
import os
import posixpath
import sys
import threading
import time
from typing import Any
import urllib.request

# taskbridge.py sits in the folder above this one, which Python leaves off
# sys.path for a script in a subfolder.
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import taskbridge  # pylint: disable=g-import-not-at-top,g-bad-import-order

RELAY = os.environ.get("TASK_RELAY_URL", "")
WORKDIR = os.environ.get("TASK_WORKDIR", "/")
EXEC_LIMIT = taskbridge.positive_int(
    os.environ.get("TASK_EXEC_LIMIT"), taskbridge.MAX_TIMEOUT_SEC
)
DEFAULT_TIMEOUT = 120
# the definitions of the task's app tools (serve.py writes them if agy does not load them all)
APP_TOOLS = os.environ.get("TASK_APP_TOOLS", "")
DEADLINE = float(os.environ.get("TASK_DEADLINE_TS") or 0)
MARGIN = float(os.environ.get("TASK_FINISH_MARGIN") or 0)
# bytes of text one result returns before its middle is cut out. agy cuts the
# middle of a tool result silently at 10,240 bytes, so this stays below that
# and says what was cut and how to read the rest (TOOL_OUTPUT_MAX).
MAX_TEXT = taskbridge.positive_int(os.environ.get("TOOL_OUTPUT_MAX"), 9_000)
# the largest image sent back (bytes, before base64), and its longest side
MAX_IMAGE_BYTES = 3_500_000
MAX_IMAGE_SIDE = 1568
IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
# the relay is local: skip any HTTP proxy
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# write_file and edit_file take turns, so concurrent edits cannot undo each other
_files = threading.Lock()


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
  """Builds a JSON Schema object definition for an MCP tool.

  Args:
    props: Mapping of property names to JSON Schema definitions.
    required: List of required property names.

  Returns:
    A JSON Schema dictionary of type `object`.
  """
  return {"type": "object", "properties": props, "required": required}


TOOLS = [
    {
        "name": "bash",
        "description": (
            "Run a bash command in the task container (no internet) and return"
            " its exit code and output. Each call starts a new shell in"
            f" {WORKDIR}: only files persist between calls, not cd or exported"
            " variables."
        ),
        "inputSchema": _schema(
            {
                "command": {"type": "string"},
                "timeout_sec": {
                    "type": "integer",
                    "description": (
                        f"Stop the command after this many seconds (default"
                        f" {DEFAULT_TIMEOUT}, at most {EXEC_LIMIT})."
                    ),
                },
            },
            ["command"],
        ),
    },
    {
        "name": "read_file",
        "description": (
            "Read a text file from the task container. A long file comes in"
            f" parts of whole lines (about {MAX_TEXT // 1000} KB): the last line"
            " of the result says at which offset to go on."
        ),
        "inputSchema": _schema(
            {
                "path": {"type": "string"},
                "offset": {
                    "type": "integer",
                    "description": "First line to return, counting from 1.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of lines to return.",
                },
            },
            ["path"],
        ),
    },
    {
        "name": "write_file",
        "description": (
            "Create or overwrite a file in the task container; parent"
            " directories are created."
        ),
        "inputSchema": _schema(
            {
                "path": {
                    "type": "string",
                    "description": "Where to write the file (always give it).",
                },
                "content": {"type": "string"},
                "append": {
                    "type": "boolean",
                    "description": (
                        "Add to the end of the file instead (write a large file"
                        " in parts)."
                    ),
                },
            },
            # path is needed, but agy would throw a call without it away with
            # all its content: write_file keeps that under a name of its own
            ["content"],
        ),
    },
    {
        "name": "edit_file",
        "description": (
            "Replace exact text in a file in the task container. old_text must"
            " occur exactly once unless replace_all is true."
        ),
        "inputSchema": _schema(
            {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            ["path", "old_text", "new_text"],
        ),
    },
    {
        "name": "view_image",
        "description": (
            "Look at an image file (png, jpg, gif or webp) in the task"
            " container, for example a drawing or a chart you rendered. An image"
            f" over {MAX_IMAGE_SIDE} px is scaled down: to read small text, crop"
            " a part with bash and look at that."
        ),
        "inputSchema": _schema({"path": {"type": "string"}}, ["path"]),
    },
]


def relay(route: str, **fields: Any) -> dict[str, Any]:
  """Posts a JSON request to the local taskbridge relay.

  Args:
    route: Relay endpoint route (`exec`, `read_file`, or `write_file`).
    **fields: JSON payload fields to include in the request body.

  Returns:
    The parsed JSON response dictionary from the relay.
  """
  req = urllib.request.Request(
      f"{RELAY}/{route}",
      data=json.dumps(fields).encode(),
      method="POST",
      headers={"Content-Type": "application/json"},
  )
  with OPENER.open(req, timeout=900) as resp:
    return json.loads(resp.read())


def resolve(path: str) -> str:
  """Resolves `path` against `WORKDIR` and normalizes it.

  Args:
    path: Absolute or workdir-relative container path.

  Returns:
    The normalized absolute POSIX path in the container.
  """
  return posixpath.normpath(
      path if path.startswith("/") else posixpath.join(WORKDIR, path)
  )


def clip(content: str, limit: int = MAX_TEXT) -> str:
  """Cuts the middle out of `content` when it is longer than `limit` bytes.

  Args:
    content: Text to clip.
    limit: UTF-8 bytes to keep (head and tail together).

  Returns:
    `content`, or its head and tail around a marker that says how much is gone.
  """
  raw = content.encode("utf-8", "replace")
  if len(raw) <= limit:
    return content
  cut = limit * 2 // 3
  head = raw[:cut].decode("utf-8", "ignore")
  tail = raw[-(limit - cut) :].decode("utf-8", "ignore")
  return (
      head
      + f"\n[... {len(content) - len(head) - len(tail)} characters cut from the middle; the full"
      " text is not shown. Read the rest in pieces: redirect long output to a"
      " file and use head, tail or grep on it, or read_file with offset and"
      " limit ...]\n"
      + tail
  )


def read_bytes(path: str) -> bytes:
  """Reads the full contents of `path` from the task container via the relay.

  Args:
    path: Absolute path inside the task container.

  Returns:
    Raw file bytes.

  Raises:
    ValueError: If the file cannot be read or exceeds the 10 MB read limit.
  """
  r = relay("read_file", path=path)
  if not r.get("ok"):
    raise ValueError(r.get("error") or f"could not read {path}")
  if r.get("truncated"):
    raise ValueError(
        f"{path} is {r.get('size')} bytes, over the 10 MB a read returns; work"
        " on it with bash"
    )
  return base64.b64decode(r["content_b64"])


def write_bytes(path: str, data: bytes, append: bool = False) -> int:
  """Writes `data` to `path` in the task container via the relay.

  Args:
    path: Absolute path inside the task container.
    data: Raw bytes to write.
    append: Whether to add to the end of the file instead of replacing it.

  Returns:
    The file's size in bytes after the write.

  Raises:
    ValueError: If the relay reports a write failure.
  """
  r = relay(
      "write_file",
      path=path,
      content_b64=base64.b64encode(data).decode(),
      append=append,
  )
  if not r.get("ok"):
    raise ValueError(r.get("error") or f"could not write {path}")
  return r.get("size", len(data))


def time_note() -> str:
  """Returns the minutes left, as a line for the end of a result, or `""`."""
  if not DEADLINE:
    return ""
  return f"\n[{max(0, int((DEADLINE - time.time()) // 60))} minutes left]"


def text(message: str) -> list[dict[str, Any]]:
  """Wraps `message` in an MCP text content block list.

  Args:
    message: Text content to return from a tool call.

  Returns:
    A single-element list containing the MCP text content block.
  """
  return [{"type": "text", "text": message}]


def bash(
    command: str, timeout_sec: int = DEFAULT_TIMEOUT
) -> list[dict[str, Any]]:
  """Runs a bash command in the task container and formats the output.

  Args:
    command: Bash command string to execute.
    timeout_sec: Maximum execution time in seconds, cut to the exec limit and to
      the time left minus the margin kept for the final answer.

  Returns:
    An MCP content list with the exit code and the clipped output.

  Raises:
    ValueError: If the relay rejects the `exec` request.
  """
  cap = EXEC_LIMIT
  if DEADLINE:
    cap = min(cap, max(1, int(DEADLINE - time.time() - MARGIN)))
  r = relay(
      "exec",
      # Python holds back what it prints into a pipe: a script stopped at its
      # time limit would lose all its output
      command=f"export PYTHONUNBUFFERED=1; {command}",
      timeout_sec=taskbridge.positive_int(timeout_sec, DEFAULT_TIMEOUT, cap),
  )
  if not r.get("ok", True):
    raise ValueError(r.get("error"))
  notes = " (timed out)" if r.get("timed_out") else ""
  notes += " (output cut by the container)" if r.get("truncated") else ""
  return text(
      f"exit code {r.get('exit_code')}{notes}\n"
      f"{clip(r.get('output') or '') or '(no output)'}{time_note()}"
  )


def read_file(
    path: str, offset: int = 1, limit: int = 0
) -> list[dict[str, Any]]:
  """Reads a text file from the task container.

  Args:
    path: Path to the file inside the task container.
    offset: 1-based first line to return.
    limit: Number of lines to return (all the rest when 0).

  Returns:
    An MCP content list with the whole lines that fit in one result, and the
    offset to go on from when there are more.
  """
  path = resolve(path)
  data = read_bytes(path)
  if b"\x00" in data[:8192]:
    return text(
        f"{path} is a binary file of {len(data)} bytes; inspect or convert it"
        " with bash (python3, unzip -l, ...)"
    )
  # split at newlines only, as grep -n and sed count lines
  lines = data.decode("utf-8", "replace").split("\n")
  lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
  if not lines:
    return text(f"{path} is empty")
  start = taskbridge.positive_int(offset, 1)
  if start > len(lines):
    return text(
        f"{path} has {len(lines)} line{'' if len(lines) == 1 else 's'}; offset"
        f" {start} is past the end"
    )
  count = taskbridge.positive_int(limit, len(lines))
  shown = lines[start - 1 : start - 1 + count]
  size = fit = 0
  for line in shown:
    size += len(line.encode("utf-8", "replace"))
    if size > MAX_TEXT:
      break
    fit += 1
  last = start + max(fit, 1) - 1
  # a line too long for one result has its middle cut out
  body = "".join(shown[:fit]) if fit else clip(shown[0])
  more = ""
  if last < len(lines):
    more = f"\n[lines {start}-{last} of {len(lines)}"
    if fit < len(shown):
      more += f"; the text limit was reached, go on with offset={last + 1}"
    more += "]"
  elif start > 1:
    more = f"\n[lines {start}-{last} of {len(lines)}]"
  return text(body + more + time_note())


def write_file(
    content: str, path: str = "", append: bool = False
) -> list[dict[str, Any]]:
  """Writes a UTF-8 text file to `path` in the task container.

  Args:
    content: Text content to write.
    path: Destination file path inside the task container. Without one the
      content is kept in a new file under /tmp.
    append: Whether to add to the end of the file instead of replacing it.

  Returns:
    An MCP content list with the file's size after the write.
  """
  named = bool(path)
  path = resolve(path) if named else f"/tmp/unnamed_{time.time_ns()}.txt"
  with _files:
    size = write_bytes(path, content.encode(), bool(append))
  note = "" if named else (
      ". No path was given, so the content was kept there: move it to its place"
      " with bash instead of writing it again"
  )
  return text(f"{path} now holds {size} bytes{note}")


def edit_file(
    path: str, old_text: str, new_text: str, replace_all: bool = False
) -> list[dict[str, Any]]:
  """Replaces `old_text` with `new_text` in a file inside the task container.

  Args:
    path: Target file path inside the task container.
    old_text: Existing substring to search for.
    new_text: Replacement string.
    replace_all: Whether to replace all occurrences instead of requiring one.

  Returns:
    An MCP content list reporting the number of replacements made.

  Raises:
    ValueError: If `old_text` is not found, or appears several times when
      `replace_all` is false.
  """
  path = resolve(path)
  with _files:
    current = read_bytes(path).decode("utf-8")
    count = current.count(old_text) if old_text else 0
    if count == 0:
      raise ValueError(f"old_text was not found in {path}")
    if count > 1 and not replace_all:
      raise ValueError(
          f"old_text occurs {count} times in {path}; add context to make it"
          " unique, or set replace_all"
      )
    write_bytes(
        path,
        current.replace(old_text, new_text, -1 if replace_all else 1).encode(),
    )
  return text(f"replaced {count if replace_all else 1} occurrence(s) in {path}")


def image_type(data: bytes) -> str | None:
  """Returns the MIME type of an image's bytes (by its magic), or `None`."""
  for magic, mime in IMAGE_MAGIC:
    if data.startswith(magic):
      return mime
  if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
    return "image/webp"
  return None


def shrink(data: bytes, mime: str) -> tuple[bytes, str] | None:
  """Scales an image down with Pillow to the size limits, when Pillow is there.

  Args:
    data: The image bytes.
    mime: Their MIME type.

  Returns:
    `(bytes, mime)` of an image within `MAX_IMAGE_SIDE` and `MAX_IMAGE_BYTES`
    (the input itself when it already fits), or `None` when it cannot be made
    to fit or Pillow is missing.
  """
  try:
    from PIL import Image  # pylint: disable=g-import-not-at-top
  except ImportError:
    return (data, mime) if len(data) <= MAX_IMAGE_BYTES else None
  try:
    image = Image.open(io.BytesIO(data))
    image.load()
  except Exception:  # pylint: disable=broad-exception-caught
    return (data, mime) if len(data) <= MAX_IMAGE_BYTES else None
  if (
      max(image.size) <= MAX_IMAGE_SIDE
      and len(data) <= MAX_IMAGE_BYTES
      and mime != "image/gif"
  ):
    return data, mime
  if image.mode in ("1", "P"):
    # these modes are scaled by dropping pixels: thin lines would vanish
    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
  image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
  has_alpha = image.mode in ("RGBA", "LA", "P") and (
      "transparency" in image.info or image.mode in ("RGBA", "LA")
  )
  attempts = [("PNG", None)] if mime == "image/png" or has_alpha else []
  attempts += [("JPEG", q) for q in (90, 80, 65, 50)]
  for fmt, quality in attempts:
    out = io.BytesIO()
    frame = image if fmt == "PNG" else image.convert("RGB")
    frame.save(out, fmt, **({"quality": quality} if quality else {}))
    if out.tell() <= MAX_IMAGE_BYTES:
      return out.getvalue(), "image/png" if fmt == "PNG" else "image/jpeg"
  return None


def size_note(before: bytes, after: bytes) -> str:
  """Returns `, 6800x4400 px, shown at 1568x1015: ...` for a caption, or `""`."""
  try:
    from PIL import Image  # pylint: disable=g-import-not-at-top

    full, sent = (Image.open(io.BytesIO(b)).size for b in (before, after))
  except Exception:  # pylint: disable=broad-exception-caught
    return ""
  note = f", {full[0]}x{full[1]} px"
  if sent != full:
    note += (
        f", shown at {sent[0]}x{sent[1]}: crop a part with bash and view that to"
        " read small text"
    )
  return note


def view_image(path: str) -> list[dict[str, Any]]:
  """Returns an image file from the task container as an MCP image block.

  Args:
    path: Path to a png, jpeg, gif or webp file in the task container.

  Returns:
    An image content block and a caption, or a text error.
  """
  path = resolve(path)
  data = read_bytes(path)
  mime = image_type(data)
  if mime is None:
    return text(
        f"{path} is not a png, jpg, gif or webp image; convert it with bash"
        " (for example PIL or pdftoppm) and view the result"
    )
  fitted = shrink(data, mime)
  if fitted is None:
    return text(
        f"{path} is a {len(data)}-byte image that cannot be sent as it is;"
        f" scale it to at most {MAX_IMAGE_SIDE} px with bash (PIL) and view"
        " the copy"
    )
  note = size_note(data, fitted[0])
  data, mime = fitted
  return [
      {
          "type": "image",
          "data": base64.b64encode(data).decode(),
          "mimeType": mime,
      },
      {"type": "text", "text": f"{path} ({mime}{note})"},
  ]


def app_tool_info(names: list[str]) -> list[dict[str, Any]]:
  """Returns the description and the arguments of the task's app tools `names`."""
  with open(APP_TOOLS, encoding="utf-8") as f:
    known = {tool["name"]: (server, tool) for server, tools in json.load(f).items() for tool in tools}
  wanted = [names] if isinstance(names, str) else names
  if not isinstance(wanted, list) or not wanted:
    raise ValueError('names is a list of tool names, for example ["mail_read_email"]')
  parts, left = [], MAX_TEXT
  for name in map(str, wanted):
    if name not in known:
      close = difflib.get_close_matches(name, known, 5, 0.4)
      parts.append(f"{name}: no such tool" + (f"; similar: {', '.join(close)}" if close else ""))
      continue
    server, tool = known[name]
    schema = json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False)
    part = f"{name} (ServerName: {server})\n{(tool.get('description') or '').strip()}\nArguments: {schema}"
    left -= len(part.encode())
    if left < 0 and parts:
      parts.append(f"Too long for one answer: ask again for {name} and what follows it.")
      break
    parts.append(part)
  return text(clip("\n\n".join(parts)))


HANDLERS = {
    "bash": bash,
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "view_image": view_image,
}
if APP_TOOLS:
  TOOLS.append({
      "name": "app_tool_info",
      "description": (
          "Show the description and the arguments of the task's app tools that are listed under Lazy in <mcp_servers>, up to"
          " about 8 at a time. Then call them with call_mcp_tool."
      ),
      "inputSchema": _schema(
          {"names": {"type": "array", "items": {"type": "string"}, "description": "Tool names as listed."}}, ["names"]),
  })
  HANDLERS["app_tool_info"] = app_tool_info
_out = threading.Lock()


def send(message: dict[str, Any]) -> None:
  """Writes a JSON-RPC message line to stdout under a lock.

  Args:
    message: JSON-RPC response dictionary.
  """
  with _out:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def call(rid: Any, params: dict[str, Any]) -> None:
  """Executes a `tools/call` request and sends the JSON-RPC response.

  Args:
    rid: JSON-RPC request ID.
    params: Request `params` dictionary containing `name` and `arguments`.
  """
  name, args = params.get("name"), params.get("arguments") or {}
  try:
    if name not in HANDLERS:
      raise ValueError(f"unknown tool {name}")
    if not isinstance(args, dict):
      raise ValueError("the arguments are a JSON object")
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {"content": HANDLERS[name](**args), "isError": False},
    })
  except Exception as exc:  # pylint: disable=broad-exception-caught
    message = (
        str(exc)
        if isinstance(exc, ValueError)
        else f"{type(exc).__name__}: {exc}"
    )
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {"content": text(f"error: {message}"), "isError": True},
    })


def error(rid: Any, code: int, message: str) -> None:
  """Sends a JSON-RPC error response to stdout.

  Args:
    rid: JSON-RPC request ID (or `None` if unknown).
    code: JSON-RPC numeric error code.
    message: Human-readable error message.
  """
  send(
      {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}
  )


def handle(pool: futures.ThreadPoolExecutor, req: Any) -> None:
  """Dispatches a single JSON-RPC message read from stdin.

  Runs `tools/call` in `pool`, so a long command does not block other requests.
  Notifications get no answer.

  Args:
    pool: Thread pool executor for running tool calls concurrently.
    req: Parsed JSON-RPC request message.
  """
  if not isinstance(req, dict):
    error(None, -32600, "invalid request: not a JSON object")
    return
  rid, method = req.get("id"), req.get("method")
  if rid is None:
    return
  params = req.get("params") if isinstance(req.get("params"), dict) else {}
  if method == "initialize":
    version = params.get("protocolVersion", "2025-06-18")
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "task", "version": "1"},
        },
    })
  elif method == "tools/list":
    send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
  elif method == "tools/call":
    pool.submit(call, rid, params)
  elif method == "ping":
    send({"jsonrpc": "2.0", "id": rid, "result": {}})
  else:
    error(rid, -32601, f"unknown method {method}")


def main() -> None:
  """Reads JSON-RPC lines from stdin and dispatches them until EOF."""
  # UTF-8 and plain newlines on every platform (Windows pipes default to the
  # ANSI code page and CRLF)
  sys.stdin.reconfigure(encoding="utf-8")
  sys.stdout.reconfigure(encoding="utf-8", newline="\n")
  pool = futures.ThreadPoolExecutor(8)
  for line in sys.stdin:
    if not line.strip():
      continue
    try:
      msg = json.loads(line)
    except ValueError:
      error(None, -32700, "parse error: not JSON")
      continue
    for req in msg if isinstance(msg, list) and msg else [msg]:
      handle(pool, req)


if __name__ == "__main__":
  main()
