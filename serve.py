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

"""Tool-calling harness for any OpenAI-compatible model endpoint.

Connects to `MODEL_BASE_URL` using `MODEL_API_KEY` and `MODEL_NAME`. The model
works in the task container through four built-in tools (`bash`, `read_file`,
`write_file`, `edit_file`) plus the task's own MCP tools, and finishes when it
provides a complete answer without calling a tool. That answer becomes the final
message. Calls go to the Chat Completions API, or to the Responses API for
OpenAI's GPT-6 models (`RESPONSES_MODELS`).

Optional environment variables: `MAX_OUTPUT_TOKENS` (default `32000`),
`COMPACT_AT_TOKENS` (default `150000`), and `REASONING_EFFORT` (default `max`
for Claude, GLM, GPT-6 and DeepSeek-V4, `high` for other models). Switches for
ablations: `PROMPT_STYLE` (`full` default, or `basic`: the shorter system prompt
and review prompt), `LINT` (`1` default, or `0`: automatic checks of the
deliverable at the review round) and `FINAL_CHECK` (`1` default, or `0`: one
request for a fuller final answer when the first is brief). `IMAGES` (`1`
default, or `0`: no `view_image` tool) and `VERIFY_ROUNDS` (`0` default: how many
times a fresh-context reviewer checks the work before the run may end).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import posixpath
import re
import shlex
import sys
import time
import types
from typing import Any

import openai
import taskbridge

try:  # normalises images for view_image; without it they go through unchanged
  from PIL import Image, ImageOps  # pylint: disable=g-import-not-at-top
except Exception:  # pylint: disable=broad-exception-caught
  Image = ImageOps = None

MODEL = os.environ.get("MODEL_NAME", "")
# The model's highest reasoning level: max for Claude, GLM, GPT-6 and
# DeepSeek-V4, high for the others (Gemini refuses max). REASONING_EFFORT
# overrides it.
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
# Gemini 4 Neon is sent no reasoning setting at all: the kit's proxy then applies the model's highest
# level, as the competition's gateway does (an explicit "high" could only lower it).
NO_EFFORT_MODELS = ("gemini-4-neon",)
EFFORT = os.environ.get("REASONING_EFFORT") or (
    ""
    if any(m in MODEL.lower() for m in NO_EFFORT_MODELS)
    else "max"
    if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS)
    else "high"
)
# OpenAI's GPT-6 models only support function tools combined with
# reasoning_effort on the Responses API. Other models also switch to
# /v1/responses if /v1/chat/completions returns a 400 directing them there.
RESPONSES_MODELS = ("gpt-6",)
RESPONSES_ONLY = re.compile(
    r"/v1/responses|not supported.{0,80} in /v1/chat/completions"
)
# Claude reuses a cached prompt prefix only where a request marks one
# (marked()); other models cache on their own.
CACHE_MARK = "claude" in MODEL.lower()
COMPACT_AT_TOKENS = int(os.environ.get("COMPACT_AT_TOKENS", "150000"))
TOOL_RESULT_CHARS = 30_000
# MCP tools are offered as functions up to this many characters of JSON in all
DIRECT_MCP_CHARS = 40_000
# functions one request may offer (OpenAI's limit), the built-in four included
MAX_TOOLS = 128
KEEP_RECENT_RESULTS = 12
FINISH_MARGIN_SEC = 180
RETRY_WAITS = (5, 15, 30, 60, 120)
# Claude binds each thinking block to everything sent before it; a request that
# replays a block after an earlier turn changed is refused with this message.
THINKING_UNBOUND = re.compile(r"bound to a different conversation", re.I)
# where the task wants its deliverable: "write your deliverable to `/path`"
DELIVERABLE_RE = re.compile(r"deliverables? (?:to|at|in) `(/[^`\s]+)`", re.I)
# other wordings: "save it as /path/name.docx", "save the files under `output/`"
SAVE_FILE_RE = re.compile(
    r"\b(?:save|write|submit|put|place|store|export|deliver)\b[^.\n/`]{0,80}?\b(?:as|to|at|in|under)\s+[`\"']?"
    r"(/[^\s`\"'<>|*]*[^\s`\"'<>|*/]\.[A-Za-z0-9]{2,5})\b", re.I)
SAVE_FOLDER_RE = re.compile(
    r"\b(?:save|write|submit|put|place|store|export|deliver)\b[^.\n/`]{0,80}?\b(?:to|in|under)\s+`((?!/)[\w-]+(?:/[\w-]+)*/)`", re.I)


def deliverable_paths(instruction: str, workdir: str) -> list[str]:
  """Returns the files (or folders) the task names as its deliverables, absolute.

  Args:
    instruction: The task text.
    workdir: The task's working directory, for a folder named relative to it.

  Returns:
    The paths in the order they are named, each once; empty if none is named.
  """
  found = DELIVERABLE_RE.findall(instruction) or SAVE_FILE_RE.findall(instruction) or [
      posixpath.join(workdir or "/", folder.rstrip("/")) for folder in SAVE_FOLDER_RE.findall(instruction)
  ]
  return list(dict.fromkeys(found))


# tool rounds after which a missing deliverable gets a reminder
WRITE_BY_STEP = int(os.environ.get("WRITE_BY_STEP", "35"))
# review rounds asked for when the model ends early with time to spare
REVIEW_ROUNDS = int(os.environ.get("REVIEW_ROUNDS", "1"))
# PROMPT_STYLE: "full" (guidance prompt, verification round) or "basic" (the short prompt)
PROMPT_STYLE = os.environ.get("PROMPT_STYLE", "full")
# LINT: "1" runs hygiene checks on the deliverable at the review round, "0" skips them
LINT = os.environ.get("LINT", "1") != "0"
# FINAL_CHECK: "1" asks once for a complete answer when the final one is brief
FINAL_CHECK = os.environ.get("FINAL_CHECK", "1") != "0"
# LEDGER: "1" (with PROMPT_STYLE=full) writes the requirements ledger tool to /tmp/ledger.py,
# adds its lines to the prompt and shows its gaps at the review round; "0" removes all of it
LEDGER = os.environ.get("LEDGER", "1") != "0" and PROMPT_STYLE == "full"
# a final answer shorter than this many characters counts as brief
FINAL_MIN_CHARS = 1200
# most replies per task cut off at the output limit with no text and no call that
# get a "continue" prompt instead of counting as an empty turn
MAX_EMPTY_LENGTH = 4
# IMAGES: "1" gives the model a view_image tool, "0" removes it and all image handling
IMAGES = os.environ.get("IMAGES", "1") != "0"
# images the history keeps when compact() runs; older ones become a text note
KEEP_IMAGES = 6
# images shown per assistant turn
MAX_TURN_IMAGES = 6
IMAGE_MAX_FILE = 20_000_000  # bytes read from a file
IMAGE_MAX_SIDE = 1568  # pixels, long side
IMAGE_MAX_PIXELS = 100_000_000  # a larger image is refused
IMAGE_PNG_BYTES = 1_500_000  # a larger PNG is sent as JPEG
IMAGE_MAX_BYTES = 3_500_000  # an encoded image is never larger
# a prompt-size estimate counts each image as this many tokens
IMAGE_TOKENS = 1500
# the image data (base64 characters) one assistant turn may add
IMAGE_TURN_CHARS = 12_000_000
# image data (base64 characters) the history may hold before compact()'s image
# cleanup runs on its own: endpoints refuse requests of about 32 MB
IMAGE_HISTORY_CHARS = 18_000_000
IMAGE_REMOVED = "[image removed: {path}; call view_image again if you need it]"
IMAGE_REFUSED = (
    "[image not available: this endpoint rejected image input; get the content"
    " as text with code instead]"
)
# VERIFY_ROUNDS: how many times a reviewer with a fresh context checks the work when
# the worker is about to finish; 0 = off (the ablation baseline)
VERIFY_ROUNDS = int(os.environ.get("VERIFY_ROUNDS") or "0")
# the reviewer's tool rounds
VERIFY_MAX_STEPS = int(os.environ.get("VERIFY_MAX_STEPS") or "40")
# where the lint script and the start-of-work marker live in the task container
LINT_PATH = "/tmp/.harness_lint.py"
START_MARK = "/tmp/.harness_start"
LEDGER_PATH = "/tmp/ledger.py"
# Per-task model budget for dev runs on our own paid key (set by
# dev/run_dev_eval.sh); unset in the submission, where both are off.
# DEV_MAX_REQUESTS: successful model calls per task. DEV_MAX_USD: estimated
# dollars per task, priced by DEV_PRICES (USD per million tokens: input, output,
# cache read, cache write; Opus 5.5 list prices). 0 = off.
DEV_MAX_REQUESTS = int(os.environ.get("DEV_MAX_REQUESTS") or "0")
DEV_MAX_USD = float(os.environ.get("DEV_MAX_USD") or "0")
# The competition's fixed prices per model (USD per 1M tokens: input, output, cache read, cache
# write; Gemini has no separate write price, so writes are charged as input). A model not listed,
# such as Opus 5.5, gets the Opus 5.5 prices.
MODEL_PRICES = {
    "gemini-4-neon": "3,15,0.15,3",
    "gemini-4-hydrogen": "1.5,7.5,0.075,1.5",
    "gemini-4-carbon": "4,20,0.2,4",
    "gemini-4-argon": "4,20,0.2,4",
}
DEV_PRICES = tuple(
    float(p)
    for p in (
        os.environ.get("DEV_PRICES")
        or MODEL_PRICES.get(MODEL.rsplit("/", 1)[-1])
        or "4,20,0.2,5"
    ).split(",")
)
# the share of the dev budget after which the model is told it is running low
BUDGET_NOTICE_AT = 0.75
# The text dev/model_proxy/cost_log.py sends when its dollar cap is reached;
# the competition endpoint never sends it.
SPEND_CAP = re.compile(r"dev spend cap")
# How endpoints word an error saying the conversation no longer fits (xAI's:
# "maximum prompt length is N but the request contains M tokens"). OpenAI's
# error for too many tools ("'tools': array too long") does not match.
CONTEXT_FULL = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many"
    r" tokens|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
# The context window and the prompt's share of it, as vLLM, OpenAI, Anthropic,
# Gemini and xAI word them in such an error.
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
MIN_OUTPUT = 1024  # the fewest output tokens to ask for
# characters an unread tool result keeps, however full the context
UNREAD_KEEP = 600
# tokens left free in the window, since tokenizers count a little differently
CONTEXT_MARGIN = 1024
# How endpoints word an error refusing a parameter or value outright, unlike one
# that names a smaller maximum.
UNSUPPORTED = re.compile(
    r"unsupported|unrecogni[sz]ed|unknown|not supported|does not support|not"
    r" (allowed|permitted)"
    r"|extra (inputs|fields)|unexpected",
    re.I,
)
# The standard fields of a streamed tool call, of its function, and of a reply's
# delta. Any other field an endpoint sends goes back with the message: Gemini
# refuses a tool call without its thought signature, which comes in the call's
# extra_content.
CALL_FIELDS = {"index", "id", "type", "function"}
FUNCTION_FIELDS = {"name", "arguments"}
DELTA_FIELDS = {
    "role",
    "content",
    "tool_calls",
    "function_call",
    "refusal",
    "audio",
    "annotations",
    "reasoning_content",
    "reasoning",
}

client = openai.AsyncOpenAI(
    base_url=os.environ.get("MODEL_BASE_URL"),
    api_key=os.environ.get("MODEL_API_KEY") or "none",
    max_retries=0,
    timeout=900,
)

# shared by the worker's and the reviewer's prompts
GRADED = """What is graded: only the files you leave where the task says, the actions you complete with the task's own \
tools, and your final answer. Nobody sees your working steps. Programs parse your files strictly and recompute your \
numbers; a reviewer reads your documents and final answer and gives credit only for what they state explicitly."""

SYSTEM_FULL = """You are an expert engineer working on a task in a Linux container. Your tools act inside it: bash \
(it starts in {workdir}), read_file, write_file and edit_file. The container has no internet access.{mcp}

""" + GRADED + """

How to work:
1. Survey first. Read the whole task, then list everything you were given: files, templates and, when the task has \
its own tools, the mailboxes, document stores and trackers. Read the documents fully, attachments included. Note the date the task is set at, which documents govern, and which are superseded, cancelled, drafts or \
about another project. When sources conflict, find the rule that says which one governs, follow it, and record the \
conflict and your choice. Every such conflict also belongs in the deliverable wherever the task asks for findings, \
discrepancies, conflicts or assumptions, even when the choice looked obvious. Look beyond the main documents: \
page comments, case descriptions, journals, drawing notes, schedule rows, revision blocks, and the code edition the permit adopts. The as-built or latest record (survey, model, addendum) governs over an older drawing. When a source \
contains an error, report it with both values and use the corrected one.
2. Keep a checklist in /tmp/checklist.md: every deliverable (file, sheet, column, section), every question the task \
asks, and every requirement and limit you find, each with its source. Update it as you work; it stays when earlier \
conversation is removed. Keep notes and scratch files under /tmp, never among the deliverables.
3. Deliver early, then improve. Within the first third of your time, write a complete first version of every \
deliverable at its final place, name and format, with real provisional values and no placeholders (TBD, n/a, "in \
progress", a 0 for an unknown). Build all deliverables from one script and rerun it after every change, so the files \
never disagree with each other or with your final design.
4. Make it right before you make it better. First meet every requirement, limit and safety check in every case or \
scenario the task covers, including scenarios it only names or describes: one \
failing element or case can fail the whole deliverable. Keep margin where an independent re-analysis could differ \
from yours (loads and quantities from the documents, capacities, table lookups, and quantities your own model \
computes, such as energy, water, flow or load): stay inside those limits by a margin sized from how much an \
independent recompute could differ (at least 0.5%; where the sources give more than one formula or routine for the \
same quantity, use the one the adopted method's own calculation path runs and size the margin from the difference \
between them; where a staging or control decision sits on a boundary, take the outcome that is worse for the limit), \
report capacities on the low \
side and demands on the high side, and round in the direction that keeps the check satisfied. Do not add margin to a \
value you choose that is exact by construction (a rating, size, setting, count): when the task rewards being close to \
the best possible result, take it as far as the limit allows. Check each requirement against every element, location \
and case it applies to (every support, every run, the whole length), not only the ones your design was built around. \
"Provide X within D of Y" requires an X at every Y: never meet it by removing X. Check geometric clearances by \
dense sampling (steps much smaller than the clearance) of the delivered geometry against every feature, with no self-chosen exemptions. Where a requirement can be \
read in more than one way, meet the reading that asks for more; never choose a reading because it is cheaper. Only \
then lower cost or improve the objective, and re-check every case after each change. \
A cheaper design that breaks a requirement scores far below a compliant one. Your cost or objective is recomputed \
from your own quantities, so over-design costs score too: price the alternatives for each element with the prices \
given. Once the design meets every requirement, search its free choices (sizes, settings, set points, counts) with \
a script that re-runs every check for each candidate; keep the best that passes all. Stop optimising when gains get small, unless the task targets the best design.
5. Compute with code, not by hand. Carry units. Follow the task's rounding rules and do not round intermediate values. \
Report the numbers your final design produces, and verify every limit and key number with a \
second method that shares no code with the design model; after any change, regenerate every total and figure that depends on it. If a term the task uses is not defined, choose the meaning that fits \
the quantity being reported and state it. Never invent an input \
the record does not give. Everything you read or write stays in your context and is paid for again on every later \
step: write each script once and change it with edit_file instead of rewriting it, let code generate tables and \
data rather than typing them out, and after the first full reading of a document look things up with targeted \
commands (grep, sed -n, a script that prints only the values you need).
6. Files that programs read (xlsx, csv, json, dxf, ifc, code):
   - Start from the templates given; keep file, sheet, column, layer and field names exactly as they are.
   - One value per cell. Numbers as plain numbers: no thousands separators, units, currency signs or remarks in a \
number cell (1234, not "1,234" or "1,234 kg"). Store computed values, not only formulas, unless the task asks for \
live formulas. One row per id, mark or line: never repeat one. Use only catalogue items, sizes, \
grids and modules the documents allow, within any limit on the number of types. Where the task or a template shows a \
line or label format, copy it exactly.
   - In a table of requirements, citations or findings: one requirement per row and one clause per row, never \
several clauses or documents in one cell. Every paragraph an adopted or cited document points to gets its own row, \
with that paragraph as the clause. Cite the governing document and one real label from it, in its usual \
citation form (its clause number, or the name of its numbered table or note; for data in a model or data file, the name of the \
property set or table it sits in, with the field named in the requirement text). Never use a label you made up, such \
as an element name or a field path. In a document without clause numbers (a schedule, data sheet, quotation, \
drawing), the label is the heading of the table, row, column or note as printed, not a general word. Word the \
requirement in the source's own terms. Where the source states a number, \
the value cell holds that number, in that source's unit, and nothing else: never a word such as "required" or "see \
table", and numbers you computed belong in the calculations, not in this table. When a clause sets its limit by \
pointing somewhere else (a table, a schedule, a settings list, another document), the numbers also go in rows that \
cite the clause itself: one row per value that applies to this scope, with the clause's own document and label and \
the number in the value cell. Rows that cite the table do not replace them, and a clause that resolves to numbers for \
this project never keeps an empty value cell. Be exhaustive: go through each governing document clause by clause and give a row to every clause, \
table entry, drawing note, model value, formula constant, required method and prohibition that applies to this scope, \
including the rules for options you did not choose and the rules that decide which document governs (order of \
precedence, amendments). A missing row costs far more than a spare one. When several documents impose the same \
requirement, give each its own row. Do not cite a superseded or out-of-scope document as authority; name it only where the task asks for conflicts. Every number in a row must be one the cited clause prints: one \
other number makes the whole row wrong. Put the rows for hard requirements (limits, required methods, prohibitions) \
first, as a table may be read only up to a cap.
   - When the task asks for a set or a count, derive it from the documents by cross-reference; do not add items to \
be safe.
   - Validate models and drawings with the library a reader would use (for IFC, ifcopenshell): entity classes and \
predefined types, units, no overlapping elements, every service connected end to end.
   - Code you deliver must run from an empty directory with only the stated inputs, within the stated time. Test it \
that way.
7. Documents people read (memo, letter, report, note): the direct answer or decision first; then each thing asked for \
under its own heading, with the value, unit, source document and section, and the working. State assumptions. If a \
fact you need is not in the record, say so and say who must provide it. Write each required determination as `label: value unit` with no other number between label and value. Commit to one plain decision for each question: no options, no \
conditional numbers; a disclaimer does not cure a figure you cannot support. Never state a figure, margin, rating or \
finding the record does not contain: say it is absent, where you looked, and who must provide it. Check the \
provenance of every result you cite: which material, revision, edition, scope and date it covers. For each finding, \
state its consequence: what it holds up, which dates or already-built work it affects, who is affected. For each \
required action, name who does it, by when, and whether that is possible before the date that matters. Give a \
verdict on every condition asked about, including those that are met. Decide only what your role is asked to decide \
and leave excluded matters alone, but do not refer upward what the governing standard already settles. Keep the \
template's sections, header, addressee, date and signature block, and say the same thing in the document, any \
record notes and your final answer. Leave no draft notes, brackets or tracked changes.
8. When the task asks for an action (send, file, log, close, update a record), do it with the task's tools and read it \
back to confirm; describing it earns nothing. Update the record the task names rather than creating a new one (look before you create), set \
statuses by their names, and put the determination and any follow-up, with its assignee, in the notes. Draft messages \
unless the task says to send them. Make exactly one copy of each deliverable, at the exact name and place asked; file \
copies to a document store last, after your final edit, so they match.
9. Check like a grader before you finish. Re-open every deliverable with a parser and compare it with the task and \
your checklist: every file, sheet, column and row present; no empty or placeholder cells; totals recomputed from your \
own rows; numbers consistent across files; drawings and models re-opened and valid. Then take your requirement list \
row by row and compute, from the delivered files, whether the final design meets it for every item, element and case \
it applies to: a requirement without such a check is a gap, and so is a design choice the documents do not permit. \
Fix what you find and rebuild.
10. You have about {minutes} minutes in total; the time left is shown after the results of your tools. Do not polish: when the checks in 9 pass, finish.

When the work is done, answer without calling a tool. That answer is graded, and it must stand on its own: the \
decision or main result first, then every item the task asked for with its values, units and sources, then the path of \
each deliverable, then assumptions and open points. Do not just point to the files."""

SYSTEM_BASIC = """You are an expert engineer working on a task in a Linux container. Your tools act inside it: bash (it \
starts in {workdir}), read_file, write_file and edit_file. The container has no internet access.{mcp}

How to work:
- Read the whole task, then look at the files you were given before choosing an approach.
- Work in small, verified steps. Compute numbers with code rather than by hand, and check units.
- When the task says how the result is checked (a time limit, a format, a test), check it that way yourself.
- Write each deliverable exactly where, under the name and in the format the task asks for. Write it early, then \
improve it.
- Produce office and binary formats (docx, xlsx, pdf, ...) with code, such as python3 and the libraries in the \
container, so they are real files of that format.
- Before you finish, open every deliverable again and check that it is complete and readable.
- You have about {minutes} minutes in total; the time left is shown after the results of your tools.

When the work is done, answer without calling a tool: a short summary of what you delivered (the path of each file) \
and the key results. That answer is graded together with your files."""

LEDGER_LINES = (
    " Keep a ledger of requirements with python3 /tmp/ledger.py (-h shows its"
    " commands): record every requirement the moment you find it (add, with"
    " --applies and --cases where it binds several elements or scenarios; define"
    " element sets once with group), record the results of your check scripts with"
    " ledger.check(id, element, case, ok, value, limit) after"
    " sys.path.insert(0, '/tmp'); import ledger, and run python3 /tmp/ledger.py gaps"
    " before you finish. Convert the documents to text (pdftotext), run python3 /tmp/ledger.py"
    " xref on them and add a row for every cited paragraph it lists. Build any requirements table the task asks for from it"
    " (export --csv)."
)
if LEDGER:  # at the end of item 2
  SYSTEM_FULL = SYSTEM_FULL.replace(
      "never among the deliverables.", "never among the deliverables." + LEDGER_LINES, 1
  )

if IMAGES:  # one sentence at the end of item 1
  SYSTEM_FULL = SYSTEM_FULL.replace(
      "record the conflict and your choice.",
      "record the conflict and your choice. You can look at images with"
      " view_image: render a drawing, a scanned page or a plot to PNG with code"
      " first when text extraction leaves gaps.",
      1,
  )

SYSTEM = SYSTEM_FULL if PROMPT_STYLE == "full" else SYSTEM_BASIC

VERIFIER_SYSTEM = """You are an independent reviewer of another engineer's finished work on a task in a Linux container. \
You have the same tools as the engineer: bash (it starts in {workdir}), read_file, write_file and edit_file. The \
container has no internet access.{mcp}

You did not see how the engineer worked. You get the task, the engineer's final answer, and the files as they are now. \
Your value is that you check from the source documents, not from the engineer's reasoning: do not open, run or import \
the engineer's scripts, notes or scratch files (everything under /tmp outside /tmp/verify). \
You must not create, change or delete anything except under /tmp/verify: put your scratch files there. Use the \
task's own tools only to read, never to act.

""" + GRADED + """ Judge the engineer's work as that grading would.

How to review:
1. Read the whole task, then the documents it gives you, fully: take the requirements from the sources themselves. \
Note which documents govern and which are superseded, amended or out of scope. List every deliverable (file, sheet, \
column, section), every question the task asks, and every requirement and limit, each with its document and clause.
2. Re-open every delivered file with a parser, not just by reading it. Check completeness against every item in your \
list: every file, sheet, column and row present, named exactly as asked.
3. Take the design from the delivered files (geometry, sizes, quantities, settings, chosen methods) and check it \
with your own code, requirement by requirement: every row of your list, and every row of the deliverable's own table \
of requirements if it has one, for every element, location and case the requirement applies to, not a sample. \
Recompute the key reported numbers the same way. A requirement the design breaks is the most serious gap. For every \
limit a reported value comes within about 2% of, build that quantity again from the source data with your own code, \
without the engineer's formulas or intermediate numbers, and compute it under each reading of every modelling choice \
the documents leave open (time step, averaging, interpolation, rounding, which rows or cases count, each formula or \
routine the sources give for the same quantity, both sides of a staging or control decision near its boundary). Report the \
spread. A value whose margin is smaller than that spread is a gap, and its fix is more margin; if you only reproduce \
the engineer's number exactly, say that you could not check it independently. A rule that asks for something within a distance of each item of a kind (a structure, \
device or access within D of every end, joint or piece of equipment) is an existence rule: list every such item and \
confirm the required thing is there, never accept a run or span being shorter than D instead. Check every limit on \
geometry (angle, bend, spacing, clearance, length between structures) at every vertex and segment. Where the engineer \
states an assumption or a reading that relaxes a requirement, test the design against the plain, stricter reading of \
the clause and report it if that fails. \
4. Where a deliverable holds a table of requirements or citations, compare it with the governing documents, document \
by document and clause by clause. Report every clause, table entry, drawing note, model value, required method, \
prohibition and rule of precedence that applies to this scope and has no row of its own: give the document, the \
label and the number it prints, so the row can be added. Report also value cells that are empty or hold a word or a \
computed number where the clause, or the table it points to, states a number, and rows that cite a superseded \
document as authority. Do not ask for rows \
to be removed, merged or relabelled for any other reason.
5. Where a deliverable holds findings, conflicts or assumptions, report every conflict between sources that you found \
and it does not list.
6. Check the hygiene of files that programs read: names exactly as asked, one value per cell, numbers stored as plain \
numbers, no empty or placeholder cells, no error values, one copy of each deliverable at the place asked.
7. Check that every action the task asked for (send, file, log, close, update a record) was really performed, by \
reading the record back, not only described.
8. Check that the final answer states the decision and every item the task asked for explicitly, with values, units \
and sources.
9. In documents people read, check that each question asked has one explicit answer a reader could quote; that no \
figure, rating or finding is stated that the record does not contain; and that each finding states its consequence \
and each required action its party and date.

You have about {minutes} minutes and at most {steps} tool rounds. When you are done, answer without calling a tool. \
Answer with the single word PASS if nothing needs fixing. Otherwise answer with a numbered list of gaps, most serious \
first, each with the evidence (file, cell or line, value) and the fix needed: first every requirement the design \
breaks (each element named), then missing deliverable items, then missing requirement rows as one compact list (one \
line each: document, clause, label, value), then the rest. Keep the report under about 15,000 characters. List only what risks a broken requirement, a \
missing item or a wrong number. Never recommend lowering a quantity, a margin or a provision to save cost, and do \
not list style preferences. A cheaper design that the documents permit may be listed only when the task asks for the \
lowest cost and the saving is large, and always after every broken requirement and missing item."""

VERIFIER_TASK = """{task}

---
The engineer's final answer:
{answer}

---
The deliverable now:
{state}
{lint}"""

VERIFIER_STOP = """Stop checking now. Answer with your report: the single word PASS if nothing needs fixing, \
otherwise the numbered list of gaps, most serious first (broken requirements, then missing items, then missing \
requirement rows one line each), each with its evidence and the fix needed."""

FIX_PROMPT = """An independent reviewer checked your work and reported:
{report}
Check each point yourself against the source documents and fix every one that is real. Where the reviewer reads a \
clause differently from you, re-read the clause and keep a design that satisfies both readings. Do not loosen a \
requirement, reduce a provision or remove rows from a table of requirements because of this report. Fix broken \
requirements and missing items first; make a change that only lowers cost last, and only if there is time to \
re-check every requirement after it. Then rebuild \
every deliverable, run your checks again on every item, and give your complete final answer."""

MCP_DIRECT = """

The task also offers its own tools (the functions named <server>__<tool>). Many take an action argument: call \
their help action or the matching *_schema tool before first use."""

MCP_CATALOG = """

The task also offers its own tools, listed below by server. Call mcp_find to see a tool's parameters, then mcp_call \
to run it.
{catalog}"""

MISSING_PROMPT = """Your deliverable is not complete yet:
{state}
The deliverable on disk when the run ends is all that is graded, and a missing one scores 0. Write a complete \
version now (every required file, provisional values where unsure), check it, then continue."""

REVIEW_PROMPT = """Before you finish: you still have about {minutes} minutes. Your deliverable now:
{state}
Use this time to raise the score. Re-read the task's grading and deliverable-format sections, open each delivered \
file and check it against them item by item: every required file, sheet, column and row present and named exactly \
as asked; numbers recomputed and consistent across files; units; every requirement and constraint addressed. Fix \
what you find in place and rebuild the deliverable. Then answer with your final summary."""

VERIFY_PROMPT = """Before you finish: about {minutes} minutes are left. Your deliverable now:
{state}
{lint}
Do one verification pass, as a reviewer who did not do the work. Do not start new optimisation.
1. Re-read the task and /tmp/checklist.md. Is every deliverable, question, requirement and limit covered?
2. Write and run a fresh check script that re-opens each delivered file with a parser: names of files, sheets, columns \
and layers as asked; no empty or placeholder cells; numbers stored as plain numbers; totals and reported values \
recomputed from the delivered rows; the same numbers in every file.
3. Confirm from the delivered values that every requirement and limit holds, with margin, in every case the task \
covers. If one does not, change the design until it does, even if cost rises.
4. Fix what you found, rebuild every deliverable, and check again.
Then give your complete final answer."""

FINAL_PROMPT = """Your final answer is graded together with your files, and the grader sees nothing else of your \
work. Your last answer was brief. Answer again, without calling a tool, with the complete final response: the decision \
or main result first, then every item the task asked for with its values, units and sources, then the path of each \
deliverable, then assumptions and open points."""

EMPTY_PROMPT = """Your last turn ended at the output limit before it produced an answer or a tool call. Continue \
with one concrete next step: a tool call, or your answer if the work is done."""

SUMMARY_PROMPT = """The conversation is getting long, so the earlier turns will be removed. Write notes that let you \
continue without them: what the task requires, what you found in the files, every file you created or changed (with \
its path and state), the numbers and decisions so far, and what remains to do. Be specific. Mention /tmp/checklist.md \
if you keep one."""

# The requirements ledger: written to LEDGER_PATH at the start of the task; the agent runs it
# with bash and imports it in its check scripts. Standard library only (3.8+).
LEDGER_SCRIPT = r'''"""Requirements ledger: python3 /tmp/ledger.py -h. Standard library only (3.8+).

Records every requirement, the element sets and cases it binds, and the checks
made, in /tmp/ledger.jsonl (append only). `gaps` lists what is still open.
Import it in check scripts: sys.path.insert(0, "/tmp"); import ledger
  ledger.add(id, doc, clause, text, value=None, unit=None, kind="other",
             hard=False, applies=None, cases=None)
  ledger.group(name, members)
  ledger.check(id, element, case, ok, value=None, limit=None, note=None)
  print(ledger.gaps())
  print(ledger.xref(["/tmp/doc1.txt", ...]))  # cited paragraphs without a row
"""
import argparse, csv, json, math, os, re, sys

PATH = os.environ.get("LEDGER_FILE") or "/tmp/ledger.jsonl"
KINDS = ("limit", "method", "prohibition", "deliverable", "question", "other")
COLUMNS = ("id", "doc", "clause", "text", "value", "unit", "kind", "hard",
           "applies", "cases", "status")
MAX_LINES = 40
TRUE = ("1", "true", "yes", "y", "x", "hard")
PASSED = TRUE + ("ok", "pass", "passed")
RANK = {"FAIL": 0, "NOCHECK": 1, "WEAK": 2, "PARTIAL": 3, "NOVALUE": 4, "NOGROUP": 5,
        "CONFLICT": 6, "DUPLICATE": 7, "SHARED": 8, "UNKNOWN": 9}

_fh = None
_fh_path = None
_known_cache = None
_known_path = None


class LedgerError(ValueError):
    pass


def _s(x):
    return "" if x is None else str(x).strip()


def _val(x):
    """A number when x reads as one, else the trimmed text, else None."""
    if x is None or isinstance(x, bool):
        return None if x is None else int(x)
    if isinstance(x, (int, float)):
        return x if math.isfinite(x) else str(x)
    t = str(x).strip()
    if not t:
        return None
    try:
        f = float(t.replace(",", "")) if re.match(r"^[-+]?[\d,]*\.?\d+(e[-+]?\d+)?$", t, re.I) else None
    except ValueError:
        f = None
    if f is not None and math.isfinite(f):
        return int(f) if f == int(f) and abs(f) < 1e15 else f
    return t


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return "%.6g" % v
    return str(v)


def _list(x):
    if x is None:
        return []
    if isinstance(x, (list, tuple, set)):
        items = [str(i) for i in x]
    else:
        items = re.split(r"[,;|]", str(x))
    out = []
    for i in items:
        i = i.strip()
        if i and i not in out:
            out.append(i)
    return out


def _truth(x):
    return x is True or _s(x).lower() in TRUE


def _append(ev):
    global _fh, _fh_path
    try:
        if _fh is None or _fh.closed or _fh_path != PATH:
            _fh = open(PATH, "a", encoding="utf-8")
            _fh_path = PATH
        _fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        _fh.flush()
    except OSError as exc:
        raise LedgerError("cannot write %s: %s" % (PATH, exc))


def _events():
    try:
        f = open(PATH, encoding="utf-8", errors="replace")
    except OSError:
        return
    with f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield ev


def _sig(ev):
    return json.dumps([ev.get(k) for k in ("doc", "clause", "text", "value", "unit", "kind", "hard", "applies", "cases")], sort_keys=True)


def _known():
    global _known_cache, _known_path
    if _known_cache is None or _known_path != PATH:
        _known_cache = {}
        _known_path = PATH
        for ev in _events():
            if ev.get("t") == "req" and "id" in ev:
                _known_cache[ev["id"]] = _sig(ev)
    return _known_cache


def add(id, doc, clause, text, value=None, unit=None, kind="other", hard=False, applies=None, cases=None):
    """Records a requirement. Returns False when an identical one is already there."""
    id, doc, clause, text = _s(id), _s(doc), _s(clause), _s(text)
    kind = _s(kind).lower() or "other"
    if not id or re.search(r"\s", id):
        raise LedgerError("id must be a non-empty word without spaces")
    if not doc or not clause or not text:
        raise LedgerError("%s: doc, clause and text are required" % id)
    if kind not in KINDS:
        raise LedgerError("%s: kind must be one of %s" % (id, "|".join(KINDS)))
    ev = {"t": "req", "id": id, "doc": doc, "clause": clause, "text": text, "value": _val(value),
          "unit": _s(unit), "kind": kind, "hard": _truth(hard), "applies": _list(applies), "cases": _list(cases)}
    known = _known()
    sig = _sig(ev)
    if known.get(id) == sig:
        return False
    _append(ev)
    known[id] = sig
    return True


def group(name, members):
    name = _s(name)
    mem = _list(members)
    if not name or re.search(r"\s", name) or not mem:
        raise LedgerError("group needs a name (no spaces) and at least one member")
    _append({"t": "group", "name": name, "members": mem})


def check(id, element, case, ok, value=None, limit=None, note=None):
    """Records one check result. The latest result per (id, element, case) counts.

    For a limit, value is the number your check computed; without one, gaps lists the row as WEAK."""
    id = _s(id)
    if not id:
        raise LedgerError("check needs an id")
    _append({"t": "chk", "id": id, "element": _s(element), "case": _s(case),
             "ok": ok.strip().lower() in PASSED if isinstance(ok, str) else bool(ok),
             "value": _val(value), "limit": _val(limit), "note": _s(note)[:300]})


def _state():
    reqs, order, dups, groups, checks = {}, [], {}, {}, {}
    for ev in _events():
        try:
            t = ev.get("t")
            if t == "req":
                i = ev["id"]
                if i in reqs:
                    dups[i] = dups.get(i, 1) + 1
                else:
                    order.append(i)
                reqs[i] = ev
            elif t == "group":
                groups[ev["name"]] = list(ev["members"])
            elif t == "chk":
                checks[(ev["id"], _s(ev.get("element")), _s(ev.get("case")))] = ev
        except (KeyError, TypeError):
            continue
    return reqs, order, dups, groups, checks


def _expand(tokens, groups, missing):
    out = []
    for tk in tokens:
        if tk.lower().startswith("all:"):
            g = tk[4:].strip()
            if g not in groups:
                missing.append(g)
                continue
            members = groups[g]
        else:
            members = [tk]
        for m in members:
            if m not in out:
                out.append(m)
    return out


def _pair(e, c):
    return "%s/%s" % (e or "-", c) if c else (e or "-")


def _short(items, n=4):
    s = ", ".join(items[:n])
    return s + (" +%d more" % (len(items) - n) if len(items) > n else "")


def _norm_text(r):
    """The requirement text without its value, for telling a restated requirement from a sibling."""
    t = " " + re.sub(r"\s+", " ", _s(r.get("text")).lower()) + " "
    v = r.get("value")
    for form in set([_fmt(v).lower(), str(v).lower()]):
        if form:
            t = re.sub(r"(?<![\w.])" + re.escape(form) + r"(?![\w]|\.\d)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _analyse(all_conflicts=False):
    reqs, order, dups, groups, checks = _state()
    by_id = {}
    for (i, e, c), ev in checks.items():
        by_id.setdefault(i, []).append(((e, c), ev))
    issues = []
    weak = []
    total = done = failing = 0
    for idx, i in enumerate(order):
        r = reqs[i]
        hard = bool(r.get("hard"))
        head = "%s%s %s %s" % (i, " [hard]" if hard else "", _s(r.get("doc")), _s(r.get("clause")))
        text = _s(r.get("text"))[:70]
        miss = []
        els = _expand(r.get("applies") or [], groups, miss)
        cases = r.get("cases") or []
        loose = not els and not cases
        exp = [("", "")] if loose else [(e, c) for e in (els or [""]) for c in (cases or [""])]
        got = by_id.get(i, [])
        have = set(k for k, _ in got)
        if loose:
            hit = 1 if got else 0
            unchecked = [] if got else ["-"]
        else:
            hit = sum(1 for k in exp if k in have)
            unchecked = [_pair(*k) for k in exp if k not in have]
        total += len(exp)
        done += hit
        def add_issue(kind, msg):
            issues.append((0 if hard else 1, RANK[kind], idx, "%s %s: %s | %s" % (kind, head, msg, text)))
        if miss:
            add_issue("NOGROUP", "group %s is not defined (group --name ... --members ...)" % _short(miss))
        bad = [(k, ev) for k, ev in got if not ev.get("ok")]
        failing += len(bad)
        if bad:
            parts = []
            for k, ev in sorted(bad, key=lambda b: b[0]):
                p = _pair(*k)
                if ev.get("value") is not None:
                    p += " value %s" % _fmt(ev["value"])
                if ev.get("limit") is not None:
                    p += " limit %s" % _fmt(ev["limit"])
                parts.append(p)
            add_issue("FAIL", "%d failing: %s" % (len(bad), _short(parts, 3)))
        if got and r.get("kind") == "limit" and isinstance(r.get("value"), (int, float)) and not any(
                isinstance(ev.get("value"), (int, float)) for _, ev in got):
            weak.append(i)
        if not got:
            add_issue("NOCHECK", "no evidence at all (%d to check)" % len(exp))
        elif unchecked:
            add_issue("PARTIAL", "%d of %d element/case pairs unchecked: %s" % (len(unchecked), len(exp), _short(unchecked)))
        if r.get("kind") == "limit" and r.get("value") is None:
            add_issue("NOVALUE", "limit requirement without a value")
        if dups.get(i):
            add_issue("DUPLICATE", "id added %d times with different content (latest kept)" % dups[i])
    if weak:
        issues.append((0, RANK["WEAK"], -1, "WEAK %d limit(s) marked without the number a check computed (value=...),"
                       " so nothing shows they were checked: %s" % (len(weak), _short(weak, 12))))
    seen = {}
    for idx, i in enumerate(order):
        r = reqs[i]
        v = r.get("value")
        if v is None or isinstance(v, str):
            continue
        key = (re.sub(r"\s+", " ", _s(r.get("doc")).lower()), re.sub(r"\s+", " ", _s(r.get("clause")).lower()), _s(r.get("unit")).lower())
        seen.setdefault(key, []).append((idx, i, v, bool(r.get("hard"))))
    shared = 0
    for key, lst in seen.items():
        if len(set(v for _, _, v, _ in lst)) < 2:
            continue
        # a real conflict: one requirement (same wording once its value is removed, same
        # elements and cases) stated with different values; siblings in one clause are not
        sub = {}
        for item in lst:
            r = reqs[item[1]]
            sub.setdefault((_norm_text(r), tuple(r.get("applies") or []), tuple(r.get("cases") or [])), []).append(item)
        real = [g for g in sub.values() if len(set(v for _, _, v, _ in g)) > 1]
        if not real:
            shared += 1
        groups_ = [lst] if all_conflicts else real
        for g in groups_:
            hard = any(h for _, _, _, h in g)
            msg = "CONFLICT %s %s: %s%s" % (reqs[g[0][1]]["doc"], reqs[g[0][1]]["clause"],
                                           ", ".join("%s=%s" % (i, _fmt(v)) for _, i, v, _ in g[:6]),
                                           " (%s)" % key[2] if key[2] else "")
            issues.append((0 if hard else 1, RANK["CONFLICT"], g[0][0], msg))
    if shared and not all_conflicts:
        issues.append((1, RANK["SHARED"], 10 ** 8, "SHARED %d clause(s) hold rows with different values (distinct requirements, not conflicts); gaps --all-conflicts lists them" % shared))
    for i in sorted(by_id):
        if i not in reqs:
            issues.append((1, RANK["UNKNOWN"], 10 ** 9, "UNKNOWN %s: %d checks recorded but no requirement added with this id" % (i, len(by_id[i]))))
    issues.sort(key=lambda t: t[:3])
    return issues, len(order), done, total, failing


def gaps(all_conflicts=False, sources=None):
    """Returns the gaps report (at most MAX_LINES lines, the last one the summary).

    With sources (text files), cited paragraphs without a ledger row are listed too."""
    issues, n, done, total, failing = _analyse(all_conflicts)
    lines = [t[3][:230] for t in issues]
    tail = xref(sources, 12).splitlines() if sources else []
    room = MAX_LINES - 2 - len(tail)
    if len(lines) > room:
        extra = len(lines) - room
        lines = lines[:room] + ["... and %d more gaps" % extra]
    if not issues:
        lines.append("no gaps found")
    lines += tail
    lines.append("%d requirements, %d pairs checked of %d, %d failing" % (n, done, total, failing))
    return "\n".join(lines)


# --- cross-references: paragraphs the documents cite that have no row ---------------------
_REF = r"\d{1,3}(?:\.\d{1,3}){1,5}"
_SPEC = r"\d{2}\s\d{2}\s\d{2}"
_KW = r"(?:\u00a7\u00a7?|\b(?:sections?|sec\.|paragraphs?|paras?\b\.?|par\.|clauses?|articles?|subparagraphs?|subsections?))"
_HEAD = re.compile(r"(?:%s\s*(?:(%s)\s*[,:-]?\s*)?|\b(%s)\s+[,:-]?\s*)(%s)(?![\d]|\.\d)" % (_KW, _SPEC, _SPEC, _REF), re.I)
_NEXT = re.compile(r"\s*(?:,|;|&|\band\b|\bor\b|\bthrough\b|\bthru\b|\bto\b|[-\u2013])\s*(?:(?:and|or)\s+)?(%s)(?![\d]|\.\d)" % _REF, re.I)
_UNIT = re.compile(r"\s*(?:%|°|(?:ft|feet|foot|in|inch|inches|mm|cm|m|kv|kw|kva|psi|psf|percent|hz|v|a|f)\b)", re.I)
XREF_FILES = 200
XREF_BYTES = 20 * 1024 * 1024


def _expand_paths(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for nm in sorted(names):
                    if nm.lower().endswith((".txt", ".md", ".csv", ".text")):
                        out.append(os.path.join(root, nm))
        else:
            out.append(p)
    return out[:XREF_FILES]


def refs_in(text):
    """Returns [(ref, spec_digits, context)] for the paragraph references cited in text."""
    found = []
    for m in _HEAD.finditer(text):
        spec = re.sub(r"\D", "", m.group(1) or m.group(2) or "")
        ctx = re.sub(r"\s+", " ", text[max(0, m.start() - 45):m.end()]).strip()
        refs, pos = [m.group(3)], m.end()
        while len(refs) < 8:
            nx = _NEXT.match(text, pos)
            if not nx or _UNIT.match(text, nx.end()):
                break
            refs.append(nx.group(1))
            pos = nx.end()
            ctx = re.sub(r"\s+", " ", text[max(0, m.start() - 45):pos]).strip()
        for r in refs:
            found.append((r, spec, ctx))
    return found


def _covered(ref, spec, rows):
    pat = re.compile(r"(?<![\d.])" + re.escape(ref) + r"(?!\.?\d)")
    for doc, clause, text in rows:
        if pat.search(clause) and (not spec or spec in re.sub(r"\D", "", doc + clause + text)):
            return True
    return False


def xref(paths, max_lines=MAX_LINES):
    """Lists the paragraphs cited in the text files that no ledger row cites in its clause."""
    reqs = _state()[0]
    rows = [(_s(r.get("doc")), _s(r.get("clause")), _s(r.get("text"))) for r in reqs.values()]
    if isinstance(paths, str):
        paths = [paths]
    files = _expand_paths(list(paths or []))
    lines, nfiles, ncited, nmiss = [], 0, 0, 0
    for path in files:
        try:
            with open(path, "rb") as f:
                raw = f.read(XREF_BYTES)
        except OSError as exc:
            lines.append("XREF %s: cannot read (%s)" % (os.path.basename(path), exc.__class__.__name__))
            continue
        if b"\0" in raw[:4096]:
            lines.append("XREF %s: not a text file (convert it first, e.g. pdftotext -layout)" % os.path.basename(path))
            continue
        nfiles += 1
        seen = {}
        for ref, spec, ctx in refs_in(raw.decode("utf-8", "replace")):
            e = seen.setdefault((ref, spec), [ctx, 0])
            e[1] += 1
        ncited += len(seen)
        miss = [(k, v) for k, v in seen.items() if not _covered(k[0], k[1], rows)]
        nmiss += len(miss)
        if miss:
            lines.append("XREF %s: %d of %d cited paragraphs have no row:" % (os.path.basename(path), len(miss), len(seen)))
            for (ref, spec), (ctx, cnt) in sorted(miss, key=lambda kv: [int(x) for x in kv[0][0].split(".")])[:8]:
                lines.append("  %s  (x%d) ...%s" % (ref, cnt, ctx[-70:]))
            if len(miss) > 8:
                lines.append("  ... and %d more" % (len(miss) - 8))
    if len(lines) > max_lines - 1:
        extra = len(lines) - (max_lines - 1)
        lines = lines[:max_lines - 1] + ["... %d more xref lines" % extra]
    lines.append("xref: %d files, %d cited paragraphs, %d without a ledger row (add rows whose clause is that paragraph)" % (nfiles, ncited, nmiss))
    return "\n".join(lines)


status = gaps


def export(path, columns=None):
    cols = [c.strip().lower() for c in (columns or ["doc", "clause", "text", "value", "unit"])]
    for c in cols:
        if c not in COLUMNS:
            raise LedgerError("unknown column %r (use %s)" % (c, ",".join(COLUMNS)))
    reqs, order, _, groups, checks = _state()
    bad = set(k[0] for k, ev in checks.items() if not ev.get("ok"))
    seen = set(k[0] for k in checks)
    rows = sorted(range(len(order)), key=lambda x: (0 if reqs[order[x]].get("hard") else 1, x))
    try:
        f = open(path, "w", encoding="utf-8", newline="")
    except OSError as exc:
        raise LedgerError("cannot write %s: %s" % (path, exc))
    with f:
        w = csv.writer(f)
        w.writerow(cols)
        for x in rows:
            r = reqs[order[x]]
            i = order[x]
            m = dict(r)
            m["hard"] = "yes" if r.get("hard") else "no"
            m["applies"] = ",".join(r.get("applies") or [])
            m["cases"] = ",".join(r.get("cases") or [])
            m["value"] = _fmt(r.get("value"))
            m["status"] = "FAIL" if i in bad else ("checked" if i in seen else "unchecked")
            w.writerow([_s(m.get(c)) for c in cols])
    return len(rows)


def _row(d, where):
    d = dict((_s(k).lower(), v) for k, v in d.items() if k is not None)
    try:
        return dict(id=d.get("id"), doc=d.get("doc"), clause=d.get("clause"), text=d.get("text"),
                    value=d.get("value"), unit=d.get("unit"), kind=d.get("kind") or "other",
                    hard=d.get("hard"), applies=d.get("applies"), cases=d.get("cases"))
    except Exception as exc:
        raise LedgerError("%s: %s" % (where, exc))


def add_many(path):
    try:
        if path.lower().endswith(".json"):
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data = data.get("requirements") or data.get("rows") or []
            if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
                raise LedgerError("json must be a list of objects")
        else:
            with open(path, encoding="utf-8-sig", newline="") as f:
                data = list(csv.DictReader(f))
    except (OSError, ValueError) as exc:
        if isinstance(exc, LedgerError):
            raise
        raise LedgerError("cannot read %s: %s" % (path, exc))
    rows = [_row(d, "row %d" % (n + 1)) for n, d in enumerate(data)]
    # validate everything first so a bad file adds nothing
    for n, r in enumerate(rows):
        if not _s(r["id"]) or not _s(r["doc"]) or not _s(r["clause"]) or not _s(r["text"]):
            raise LedgerError("row %d: id, doc, clause and text are required" % (n + 1))
        if _s(r["kind"]).lower() not in KINDS:
            raise LedgerError("row %d: kind must be one of %s" % (n + 1, "|".join(KINDS)))
        if re.search(r"\s", _s(r["id"])):
            raise LedgerError("row %d: id must not contain spaces" % (n + 1))
    return sum(1 for r in rows if add(**r)), len(rows)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        print("ledger: error: %s" % message)
        sys.exit(2)


def _parser():
    p = _Parser(prog="ledger.py", description="Requirements ledger (data: %s)" % PATH)
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)
    a = sub.add_parser("add", help="record one requirement")
    a.add_argument("--id", required=True)
    a.add_argument("--doc", required=True)
    a.add_argument("--clause", required=True)
    a.add_argument("--text", required=True)
    a.add_argument("--value")
    a.add_argument("--unit")
    a.add_argument("--kind", default="other", help="|".join(KINDS))
    a.add_argument("--hard", action="store_true")
    a.add_argument("--applies", help='"E1,E2" or "all:<group>"')
    a.add_argument("--cases", help='"C1,C2"')
    m = sub.add_parser("add-many", help="record requirements from a .csv or .json file")
    m.add_argument("file")
    g = sub.add_parser("group", help="define an element set")
    g.add_argument("--name", required=True)
    g.add_argument("--members", required=True)
    c = sub.add_parser("check", help="record one check result")
    c.add_argument("--id", required=True)
    c.add_argument("--element", default="")
    c.add_argument("--case", default="")
    ex = c.add_mutually_exclusive_group(required=True)
    ex.add_argument("--ok", action="store_true")
    ex.add_argument("--fail", action="store_true")
    c.add_argument("--value")
    c.add_argument("--limit")
    c.add_argument("--note")
    for name, text in (("status", "same as gaps"), ("gaps", "what is still open")):
        q = sub.add_parser(name, help=text)
        q.add_argument("--if-entries", action="store_true", help="print nothing when the ledger is empty")
        q.add_argument("--all-conflicts", action="store_true", help="list every clause whose rows differ in value")
        q.add_argument("--sources", nargs="+", metavar="FILE", help="text files (or folders) of the documents: also list cited paragraphs without a row")
    x = sub.add_parser("xref", help="list paragraphs cited in text files that no row cites")
    x.add_argument("files", nargs="+", help="text files or folders (convert a pdf first: pdftotext -layout)")
    e = sub.add_parser("export", help="write the requirements to a csv")
    e.add_argument("--csv", required=True, dest="path")
    e.add_argument("--columns", help=",".join(COLUMNS) + " (default doc,clause,text,value,unit)")
    return p


def main(argv=None):
    p = _parser()
    a = p.parse_args(argv)
    try:
        if a.cmd == "add":
            new = add(a.id, a.doc, a.clause, a.text, a.value, a.unit, a.kind, a.hard, a.applies, a.cases)
            print("added %s" % a.id if new else "unchanged %s" % a.id)
        elif a.cmd == "add-many":
            new, n = add_many(a.file)
            print("added %d of %d rows (%d unchanged)" % (new, n, n - new))
        elif a.cmd == "group":
            group(a.name, a.members)
            print("group %s: %d members" % (a.name, len(_list(a.members))))
        elif a.cmd == "check":
            check(a.id, a.element, a.case, a.ok, a.value, a.limit, a.note)
            print("recorded %s %s" % (a.id, "ok" if a.ok else "FAIL"))
        elif a.cmd in ("status", "gaps"):
            if not (a.if_entries and not any(True for _ in _events())):
                print(gaps(a.all_conflicts, a.sources))
        elif a.cmd == "xref":
            print(xref(a.files))
        elif a.cmd == "export":
            n = export(a.path, a.columns.split(",") if a.columns else None)
            print("wrote %d rows to %s" % (n, a.path))
        else:
            p.print_help()
            return 2
    except LedgerError as exc:
        print("ledger: error: %s" % exc)
        return 1
    except Exception as exc:
        print("ledger: error: %s: %s" % (type(exc).__name__, exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

# Hygiene checks on the deliverable, run in the task container with python3 (3.8+,
# standard library only) at the review round: python3 script.py PATH [PATH ...].
# Prints at most ~40 lines, each "path[!member][:sheet]: finding", or nothing.
LINT_SCRIPT = r'''import csv, io, json, os, re, sys, zipfile
import xml.etree.ElementTree as ET

MAXFILES, MAXLINES, MAXCHARS, BIG = 200, 40, 3000, 50 * 1024 * 1024
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
WNS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
PLACEHOLDERS = {
    "tbd", "tbc", "todo", "n/a", "na", "nan", "inf", "xxx", "???",
    "placeholder", "in progress", "to be determined", "to be confirmed",
}
PARTS = ("<fill", "lorem ipsum")
ERRORS = {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A"}
NUM = re.compile(r"^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")
THOUSANDS = re.compile(r"^-?\$?\d{1,3}(,\d{3})+(\.\d+)?$")
UNIT = re.compile(
    r"^[-+]?\$?\d[\d,]*(\.\d+)?\s*(%|[A-Za-z°µ][A-Za-z0-9°µ/^*.²³-]{0,9})$"
)
PHRASES = re.compile(
    r"\b(?:tbd|todo|in progress|placeholder|lorem ipsum|xxx)\b|\[insert", re.I
)
SKIP_DIRS = {"node_modules", "__pycache__", ".git", ".cache"}
OUT = []


def add(label, msg):
  OUT.append("%s: %s" % (label, msg))


def col_letters(i):
  s, i = "", i + 1
  while i:
    i, r = divmod(i - 1, 26)
    s = chr(65 + r) + s
  return s


def examples(cells, n=3):
  return ", ".join("%s '%s'" % (c[2], c[0][:20]) for c in cells[:n])


def table_findings(rows):
  """rows: non-blank rows of cells (text, kind, ref, col); kind n/s/e/o."""
  data = rows[1:]
  if not data:
    return ["no data rows (only a header row or nothing)"]
  out = []
  cells = [c for r in rows for c in r]
  ph = [
      c for c in cells
      if c[1] == "s"
      and (c[0].strip().lower() in PLACEHOLDERS
           or any(p in c[0].lower() for p in PARTS))
  ]
  if ph:
    out.append("%d placeholder cell(s), e.g. %s" % (len(ph), examples(ph)))
  err = [c for c in cells if c[1] == "e" or c[0].strip() in ERRORS]
  if err:
    out.append("%d error value(s), e.g. %s" % (len(err), examples(err)))
  total, numeric = {}, {}
  for r in data:
    for c in r:
      total[c[3]] = total.get(c[3], 0) + 1
      numeric[c[3]] = numeric.get(c[3], 0) + (c[1] == "n")
  # thousands separators are always a number written as text; a number with a
  # unit only where the rest of its column is numeric
  bad = [
      c for r in data for c in r
      if c[1] == "s" and (
          THOUSANDS.match(c[0].strip())
          or (UNIT.match(c[0].strip()) and numeric[c[3]] * 2 > total[c[3]])
      )
  ]
  if bad:
    out.append("%d number(s) stored as text, e.g. %s" % (len(bad), examples(bad)))
  return out


def xlsx_findings(label, z):
  names = z.namelist()

  def load(n):
    if z.getinfo(n).file_size > BIG:
      raise ValueError("%s is too large to check" % n)
    return ET.fromstring(z.read(n))

  sst = []
  if "xl/sharedStrings.xml" in names:
    for si in load("xl/sharedStrings.xml").iter(NS + "si"):
      sst.append("".join(t.text or "" for t in si.iter(NS + "t")))
  rels = {}
  if "xl/_rels/workbook.xml.rels" in names:
    for r in load("xl/_rels/workbook.xml.rels"):
      rels[r.get("Id")] = r.get("Target") or ""
  sheets = []
  for i, s in enumerate(load("xl/workbook.xml").iter(NS + "sheet")):
    target = rels.get(s.get(RNS + "id"))
    if target:
      path = target[1:] if target.startswith("/") else "xl/" + target
    else:
      path = "xl/worksheets/sheet%d.xml" % (i + 1)
    sheets.append((s.get("name") or path, path))
  for name, path in sheets:
    sl = "%s:%s" % (label, name)
    try:
      rows, nocache = [], []
      for row in load(path).iter(NS + "row"):
        cells = []
        for c in row.findall(NS + "c"):
          ref, t = c.get("r") or "", c.get("t")
          v = c.find(NS + "v")
          vt = (v.text or "") if v is not None else ""
          if c.find(NS + "f") is not None and not vt.strip():
            nocache.append(ref)
          if t == "inlineStr":
            text, kind = "".join(x.text or "" for x in c.iter(NS + "t")), "s"
          elif t == "s":
            ok = vt.strip().isdigit() and int(vt) < len(sst)
            text, kind = (sst[int(vt)] if ok else ""), "s"
          elif t == "str":
            text, kind = vt, "s"
          elif t == "e":
            text, kind = vt, "e"
          elif t == "b":
            text, kind = vt, "o"
          else:
            text, kind = vt, "n"
          if not text.strip():
            continue
          m = re.match(r"[A-Z]+", ref)
          cells.append((text, kind, ref, m.group() if m else str(len(cells))))
        if cells:
          rows.append(cells)
      found = table_findings(rows)
      if nocache:
        found.append(
            "%d formula cell(s) without a cached value, e.g. %s"
            % (len(nocache), ", ".join(nocache[:3]))
        )
      for f in found:
        add(sl, f)
    except Exception as e:
      add(sl, "could not read: %s" % e)


def csv_findings(label, data, delimiter):
  try:
    text = data.decode("utf-8-sig")
  except UnicodeDecodeError as e:
    return add(label, "is not valid UTF-8: %s" % e)
  reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
  rows, ragged, width = [], [], None
  for fields in reader:
    if not fields:
      continue
    if width is None:
      width = len(fields)
    elif len(fields) != width:
      ragged.append(reader.line_num)
    n = len(rows) + 1
    rows.append([
        (f, "n" if NUM.match(f.strip()) else "s", "%s%d" % (col_letters(i), n), i)
        for i, f in enumerate(fields) if f.strip()
    ])
  rows = [r for r in rows if r]
  if ragged:
    add(label, "%d row(s) with a different column count than the header (%d), "
        "e.g. line %s" % (len(ragged), width, ", ".join(map(str, ragged[:3]))))
  for f in table_findings(rows):
    add(label, f)


def text_findings(label, text):
  found = sorted({m.group().lower() for m in PHRASES.finditer(text)})
  if found:
    add(label, "placeholder text: " + ", ".join(found[:6]))
  if re.search(r"_{3,}", text):
    add(label, "run of 3+ underscores (a blank to fill in?)")
  if len(text.strip()) < 200:
    add(label, "only %d characters of text" % len(text.strip()))


def docx_findings(label, z):
  xml = z.read("word/document.xml")
  root = ET.fromstring(xml)
  text = "\n".join(
      "".join(t.text or "" for t in p.iter(WNS + "t")) for p in root.iter(WNS + "p")
  )
  text_findings(label, text)
  if re.search(rb"<w:(ins|del)[ >/]", xml):
    add(label, "tracked changes (insertions or deletions) in the document")
  if "word/comments.xml" in z.namelist():
    n = len(list(ET.fromstring(z.read("word/comments.xml")).iter(WNS + "comment")))
    if n:
      add(label, "%d comment(s) in the document" % n)


def inspect(label, name, data):
  ext = os.path.splitext(name.lower())[1]
  if not data:
    if os.path.basename(name) not in ("__init__.py", ".gitkeep"):
      add(label, "empty file (0 bytes)")
    return
  try:
    if ext in (".xlsx", ".xlsm"):
      xlsx_findings(label, zipfile.ZipFile(io.BytesIO(data)))
    elif ext == ".docx":
      docx_findings(label, zipfile.ZipFile(io.BytesIO(data)))
    elif ext == ".zip":
      z = zipfile.ZipFile(io.BytesIO(data))
      bad = z.testzip()
      if bad:
        add(label, "corrupt member %s" % bad)
      members = [i for i in z.infolist() if not i.filename.endswith("/")]
      if len(members) > MAXFILES:
        add(label, "more than %d files; the rest not checked" % MAXFILES)
      for i in members[:MAXFILES]:
        # nested zips are not opened
        if i.file_size <= BIG and not i.filename.lower().endswith(".zip"):
          inspect("%s!%s" % (label, i.filename), i.filename, z.read(i))
    elif ext in (".csv", ".tsv"):
      csv_findings(label, data, "\t" if ext == ".tsv" else ",")
    elif ext == ".json":
      json.loads(data.decode("utf-8-sig"))
    elif ext == ".py":
      compile(data, name, "exec")
    elif ext in (".md", ".txt"):
      text_findings(label, data.decode("utf-8", "replace"))
    elif ext == ".dxf":
      t = data.decode("latin-1")
      if not t.startswith("AutoCAD Binary DXF"):
        for marker in ("SECTION", "EOF"):
          if marker not in t:
            add(label, 'no "%s" marker' % marker)
    elif ext == ".ifc":
      if not data.lstrip()[:12] == b"ISO-10303-21":
        add(label, "does not start with ISO-10303-21")
    elif ext == ".pdf":
      if not data.startswith(b"%PDF"):
        add(label, 'does not start with "%PDF"')
  except zipfile.BadZipFile as e:
    add(label, "cannot be opened as a zip file: %s" % e)
  except (SyntaxError, ValueError) as e:
    add(label, "does not %s: %s" % ("compile" if ext == ".py" else "parse", e))
  except Exception as e:
    add(label, "could not read: %s" % e)


def check_file(p):
  try:
    if os.path.getsize(p) > 100 * 1024 * 1024:
      return
    with open(p, "rb") as f:
      inspect(p, p, f.read())
  except Exception as e:
    add(p, "could not read: %s" % e)


def check_path(p):
  if os.path.isdir(p):
    n = 0
    for root, dirs, files in os.walk(p):
      dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
      for f in sorted(files):
        n += 1
        if n > MAXFILES:
          return add(p, "more than %d files; the rest not checked" % MAXFILES)
        check_file(os.path.join(root, f))
  elif os.path.isfile(p):
    check_file(p)
  else:
    add(p, "does not exist")


def main():
  for p in sys.argv[1:]:
    try:
      check_path(p)
    except Exception as e:
      add(p, "could not read: %s" % e)
  lines = [l[:300] for l in OUT]
  if len(lines) > MAXLINES:
    more = len(lines) - (MAXLINES - 1)
    lines = lines[:MAXLINES - 1] + ["... %d more findings" % more]
  text = "\n".join(lines)
  if len(text) > MAXCHARS:
    text = text[:MAXCHARS - 20].rsplit("\n", 1)[0] + "\n... (output cut)"
  if text:
    sys.stdout.buffer.write((text + "\n").encode("utf-8", "replace"))


try:
  main()
except Exception:
  pass
sys.exit(0)
'''


def tool(
    name: str, description: str, required: list[str], **properties: Any
) -> dict[str, Any]:
  """Builds an OpenAI function-tool definition dictionary.

  Args:
    name: Tool function name.
    description: Human-readable tool description.
    required: List of required parameter names.
    **properties: Parameter JSON Schema definitions keyed by parameter name.

  Returns:
    An OpenAI function-tool specification dictionary.
  """
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": required,
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command in the task container and return its exit code and"
        " output. Each call starts a new shell in the working directory: only"
        " files persist between calls.",
        ["command"],
        command={"type": "string"},
        timeout_sec={
            "type": "integer",
            "description": (
                "Stop the command after this many seconds (default 120)."
            ),
        },
    ),
    tool(
        "read_file",
        "Read a text file from the task container.",
        ["path"],
        path={"type": "string"},
    ),
    tool(
        "write_file",
        "Create or overwrite a file in the task container; parent directories"
        " are created.",
        ["path", "content"],
        path={"type": "string"},
        content={"type": "string"},
        append={
            "type": "boolean",
            "description": (
                "Add to the end of the file instead (write a large file in"
                " parts)."
            ),
        },
    ),
    tool(
        "edit_file",
        "Replace exact text in a file. old_text must occur exactly once unless"
        " replace_all is true.",
        ["path", "old_text", "new_text"],
        path={"type": "string"},
        old_text={"type": "string"},
        new_text={"type": "string"},
        replace_all={"type": "boolean"},
    ),
]
VIEW_IMAGE = tool(
    "view_image",
    "Look at an image file in the task container (png, jpg, gif, webp, bmp,"
    " tiff). To look at a PDF page or a drawing, first render it to PNG with"
    " code (for example pdftoppm -r 100 -png, or pymupdf), then call this.",
    ["path"],
    path={"type": "string"},
)
if IMAGES:
  TOOLS.append(VIEW_IMAGE)
MCP_TOOLS = [
    tool(
        "mcp_find",
        "Show the description and parameters of the task's own tools that match"
        " a query.",
        ["query"],
        query={
            "type": "string",
            "description": "A tool name, or words describing what you need.",
        },
    ),
    tool(
        "mcp_call",
        "Run one of the task's own tools.",
        ["tool", "arguments"],
        tool={"type": "string", "description": "The tool's name as listed."},
        arguments={"type": "object"},
    ),
]


def clip(text: str, limit: int = TOOL_RESULT_CHARS) -> str:
  """Truncates `text` in the middle if it exceeds `limit` characters.

  Args:
    text: String to clip.
    limit: Maximum character length before truncation.

  Returns:
    The original string if within `limit`, or a middle-truncated string.
  """
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} characters cut"
      f" ...]\n{text[-(limit - head):]}"
  )


REPORT_CHARS = 40_000


RESTORE_PROMPT = """A check of your work left a deliverable damaged, and it could not be put back automatically:
{lost}
First copy each file back from its good copy and check that it opens and is complete. Then give your complete final \
answer again."""


def put_back_cmd(path: str, copy: str) -> str:
  """Returns a shell command that replaces `path` with `copy`, or leaves it as it is.

  The copy is written next to `path` first and swapped in only when complete, so
  a full disk or a missing backup never costs the file that is there now.
  """
  path = path.rstrip("/") or path
  q, new, old = (shlex.quote(path + end) for end in ("", ".harness_new", ".harness_old"))
  return (
      f"( if [ -e {old} ] && [ ! -e {q} ]; then mv {old} {q}; fi;"
      f" mkdir -p \"$(dirname {q})\" && rm -rf {new} {old}"
      f" && cp -a {shlex.quote(copy)} {new}"
      f" && {{ if [ -e {q} ] || [ -L {q} ]; then mv {q} {old}; fi; }}"
      f" && {{ mv {new} {q} || {{ mv {old} {q}; false; }}; }}"
      f" && rm -rf {old}; rc=$?; rm -rf {new}; exit $rc )"
  )


async def put_back(session: Any, path: str, copy: str, digest: str, checksum_cmd: str) -> str:
  """Restores `path` from `copy` and checks the result; tries up to three times.

  Args:
    session: The task session.
    path: The deliverable.
    copy: Its backup in the task container.
    digest: The checksum `checksum_cmd` printed when the backup was made.
    checksum_cmd: The command that prints the checksum of `path`.

  Returns:
    "" once `path` has that checksum again, else why it does not.
  """
  why, start = "", time.monotonic()
  for wait in (0, 2, 5):
    if time.monotonic() - start > 240:  # a container that hangs: leave time to finish
      break
    await asyncio.sleep(wait)
    try:
      done = await session.exec(put_back_cmd(path, copy), 300)
      result = await session.exec(checksum_cmd, 120)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      why = f"{type(exc).__name__}: {exc}"
      continue
    lines = (result.get("output") or "").strip().splitlines()
    if lines and lines[-1].strip() == digest:
      return ""
    why = f"exit code {done.get('exit_code')}: {(done.get('output') or '').strip()}"
  return why[:300]


def restore_prompt(lost: dict[str, str]) -> str:
  """Returns the prompt for deliverables `put_back` could not restore ({path: backup}), or ""."""
  if not lost:
    return ""
  return RESTORE_PROMPT.format(lost="\n".join(f"- {path} (good copy: {copy})" for path, copy in lost.items()))


def fix_prompt(report: str) -> str:
  """Builds the worker's fix prompt from a reviewer report.

  The reviewer lists the most serious gaps first, so a long report is cut at
  the end, never in the middle (a middle cut once dropped the two findings
  that decided the gate).
  """
  if len(report) > REPORT_CHARS:
    report = (
        f"{report[:REPORT_CHARS]}\n[... the last {len(report) - REPORT_CHARS}"
        " characters of the report were cut]"
    )
  return FIX_PROMPT.format(report=report)


def parse_arguments(call: dict[str, Any]) -> dict[str, Any] | str:
  """Parses a tool call's arguments into a dict or returns an error string.

  Rewrites `call["arguments"]` as canonical JSON (`"{}"` when invalid) because
  endpoints reject conversations containing malformed tool-call arguments.

  Args:
    call: Tool-call dictionary with an `arguments` JSON string field.

  Returns:
    The parsed arguments dictionary, or an error string for the model.
  """

  def reject(constant):
    raise ValueError(f"{constant} is not valid JSON")

  try:
    args = json.loads(call["arguments"] or "{}", parse_constant=reject)
    if not isinstance(args, dict):
      raise ValueError("the arguments must be a JSON object")
    call["arguments"] = (
        json.dumps(args, ensure_ascii=False)
        .encode("utf-8", "replace")
        .decode("utf-8")
    )
    return args
  except ValueError as exc:
    call["arguments"] = "{}"
    return (
        f"error: the arguments are not a valid JSON object ({exc}); send the"
        " call again"
    )


def unique_name(name: str, taken: Any) -> str:
  """Truncates `name` to 64 chars and appends `_2`, `_3`, ... if in `taken`.

  Args:
    name: Desired function name.
    taken: Collection or mapping of already-used function names.

  Returns:
    A unique function name of at most 64 characters.
  """
  candidate, n = name[:64], 1
  while candidate in taken:
    n += 1
    candidate = f"{name[:63 - len(str(n))]}_{n}"
  return candidate


def is_image(part: Any) -> bool:
  """Returns whether `part` is an image part of a message's content list."""
  return isinstance(part, dict) and part.get("type") == "image_url"


def text_of(content: Any) -> str:
  """Returns the text of a message's content: a string, or a list of parts.

  Args:
    content: A message's `content`; image parts count as no text.

  Returns:
    The text parts joined by newlines, or "" for None.
  """
  if isinstance(content, list):
    return "\n".join(
        str(p.get("text") or "")
        for p in content
        if isinstance(p, dict) and p.get("type") == "text"
    )
  return content or ""


def passed(report: str) -> bool:
  """Returns whether a reviewer's report is a PASS (and lists no numbered gap)."""
  return bool(re.match(r"\W*pass\b", report, re.I)) and not gap_count(report)


def gap_count(report: str) -> int:
  """Returns the number of numbered lines in a reviewer's report."""
  return len(re.findall(r"^\s*\d+[.)]", report, re.M))


def prepare_image(data: bytes) -> tuple[bytes, str, str] | str:
  """Normalises an image for the model.

  With Pillow: transparency is flattened onto white, the long side shrinks to at
  most IMAGE_MAX_SIDE pixels, and the result is a PNG, or a JPEG when the PNG
  exceeds IMAGE_PNG_BYTES; it never exceeds IMAGE_MAX_BYTES. Without Pillow, a
  png, jpeg, gif or webp of up to IMAGE_MAX_BYTES passes through unchanged.

  Args:
    data: The file's bytes.

  Returns:
    (encoded bytes, MIME type, size note such as "1200x800"), or an error
    message for the model.
  """
  if Image is None:
    kinds = {
        b"\x89PNG\r\n\x1a\n": "image/png",
        b"\xff\xd8\xff": "image/jpeg",
        b"GIF87a": "image/gif",
        b"GIF89a": "image/gif",
    }
    mime = next((m for sig, m in kinds.items() if data.startswith(sig)), None)
    if mime is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
      mime = "image/webp"
    if mime is None:
      return (
          "error: this is not a png, jpeg, gif or webp image (other formats"
          " cannot be shown here); convert it to PNG with code first"
      )
    if len(data) > IMAGE_MAX_BYTES:
      return (
          f"error: the image is {len(data) // 1000} KB, over the"
          f" {IMAGE_MAX_BYTES // 1000} KB limit; downscale it with code first"
          " (for example to 1500 pixels on the long side)"
      )
    return data, mime, f"{len(data) // 1000} KB"
  try:
    img = Image.open(io.BytesIO(data))
    if img.size[0] * img.size[1] > IMAGE_MAX_PIXELS:
      return (
          f"error: the image is {img.size[0]}x{img.size[1]} pixels, too large"
          " to open here; downscale it with code first"
      )
    img.load()
    img = ImageOps.exif_transpose(img)
    size = img.size
    if img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    ):
      # a transparent drawing would show black on black otherwise
      rgba = img.convert("RGBA")
      img = Image.new("RGB", rgba.size, "white")
      img.paste(rgba, mask=rgba.getchannel("A"))
    elif img.mode in ("I", "I;16", "I;16L", "I;16B", "F"):
      # high bit depth (scientific scans): stretch to 8 bits, not clip
      img = img.convert("F")
      low, high = img.getextrema()
      if high > low:
        img = img.point(lambda v: (v - low) * (255.0 / (high - low)))
      img = img.convert("RGB")
    elif img.mode != "RGB":
      img = img.convert("RGB")
    for side, quality in ((IMAGE_MAX_SIDE, 85), (1200, 75), (800, 70)):
      small = img.copy()
      small.thumbnail(
          (side, side), getattr(Image, "Resampling", Image).LANCZOS
      )
      buf = io.BytesIO()
      small.save(buf, "PNG")
      if buf.tell() <= IMAGE_PNG_BYTES:
        return buf.getvalue(), "image/png", _size_note(size, small.size)
      buf = io.BytesIO()
      small.save(buf, "JPEG", quality=quality)
      if buf.tell() <= IMAGE_MAX_BYTES:
        return buf.getvalue(), "image/jpeg", _size_note(size, small.size)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return (
        f"error: this file could not be read as an image ({type(exc).__name__}):"
        " is it really a png, jpg, gif, webp, bmp or tiff?"
    )
  return "error: the image could not be made small enough; downscale it with code"


def _size_note(original: tuple[int, int], sent: tuple[int, int]) -> str:
  note = f"{original[0]}x{original[1]}"
  if sent != original:
    note += f", shown at {sent[0]}x{sent[1]}"
  return note


def visible(text: str) -> str:
  """Strips `<think>...</think>` reasoning blocks from `text`.

  Args:
    text: Assistant response content string (or a content list's text).

  Returns:
    The trimmed response text with inline `<think>` blocks removed.
  """
  return re.sub(
      r"<think>.*?(</think>|$)", "", text_of(text), flags=re.S
  ).strip()


def extra_fields(part: Any, known: set[str]) -> dict[str, Any]:
  """Extracts non-null extra fields from a streamed SDK object `part`.

  The OpenAI SDK stores undeclared provider fields in `part.model_extra`.

  Args:
    part: Streamed Pydantic model object (delta, tool call, or function).
    known: Set of standard field names to exclude.

  Returns:
    Dictionary of extra fields not in `known` whose values are not `None`.
  """
  fields = getattr(part, "model_extra", None) or {}
  return {k: v for k, v in fields.items() if k not in known and v is not None}


def merged(old: Any, new: Any, key: str = "") -> Any:
  """Merges a single delta's extra field value `new` into `old`.

  Merges dictionaries key-by-key, concatenates lists, and replaces scalars.
  Delegates `thinking_blocks` lists to `thinking_blocks()`.

  Args:
    old: Accumulated field value so far.
    new: Incoming delta field value.
    key: Field name being merged.

  Returns:
    The merged field value.
  """
  if key == "thinking_blocks" and isinstance(new, list):
    return thinking_blocks(old if isinstance(old, list) else [], new)
  if isinstance(old, dict) and isinstance(new, dict):
    return {**old, **{k: merged(old.get(k), v, k) for k, v in new.items()}}
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def thinking_blocks(
    blocks: list[dict[str, Any]], new: list[Any]
) -> list[dict[str, Any]]:
  """Accumulates streamed Claude `thinking_blocks` deltas.

  Joins consecutive deltas into the current block until a `signature` closes it;
  redacted blocks (containing `data`) arrive whole and are kept separate.

  Args:
    blocks: Existing list of accumulated thinking blocks.
    new: New list of thinking block deltas from the stream chunk.

  Returns:
    Updated list of thinking block dictionaries.
  """
  out = [dict(b) for b in blocks]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or b.get("data")
        or last.get("type") != b.get("type")
    ):
      out.append(dict(b))
      continue
    last["thinking"] = (last.get("thinking") or "") + (b.get("thinking") or "")
    if b.get("signature"):
      last["signature"] = b["signature"]
  return out


def signed(block: Any) -> bool:
  """Returns whether `block` has a `signature` or redacted `data` field.

  Args:
    block: Candidate thinking block dictionary.

  Returns:
    `True` if Claude will accept `block` in a subsequent turn, else `False`.
  """
  return isinstance(block, dict) and bool(
      block.get("signature") or block.get("data")
  )


def drop_thinking(
    message: dict[str, Any], unless: Any = lambda block: False
) -> dict[str, Any]:
  """Filters `thinking_blocks` in `message`, keeping blocks matching `unless`.

  Args:
    message: Assistant message dictionary to modify in place.
    unless: Predicate `unless(block)` returning `True` for blocks to keep.

  Returns:
    The modified `message` dictionary.
  """
  if isinstance(message.get("thinking_blocks"), list):
    message["thinking_blocks"] = [
        b for b in message["thinking_blocks"] if unless(b)
    ]
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(
      fields.get("thinking_blocks"), list
  ):
    message["provider_specific_fields"] = {
        **fields,
        "thinking_blocks": [b for b in fields["thinking_blocks"] if unless(b)],
    }
  return message


def marked(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Returns the messages a Chat Completions call sends.

  For Claude, this is a copy whose system prompt and newest message carry
  `cache_control` (2 of Claude's 4 cache breakpoints), so every turn reads the
  conversation so far from the cache instead of paying for all of it again.
  The stored conversation stays as it is.

  Args:
    messages: The conversation so far.

  Returns:
    `messages` itself for other models, or the marked copy for Claude.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    texts = [
        n
        for n, p in enumerate(content)
        if isinstance(p, dict) and p.get("type") == "text"
    ] if isinstance(content, list) else []
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    elif texts:  # the last text part, never an image part
      parts = list(content)
      parts[texts[-1]] = {
          **parts[texts[-1]],
          "cache_control": {"type": "ephemeral"},
      }
      out[i] = {**m, "content": parts}
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


def response_parts(parts: list[Any], role: str) -> list[dict[str, Any]]:
  """Converts a content list's parts to Responses API input parts.

  Args:
    parts: Chat Completions content parts (`text`, `image_url`).
    role: The message's role; a system message cannot carry images.

  Returns:
    `input_text` and `input_image` parts. Where images are not allowed, an image
    becomes a text note.
  """
  out = []
  for p in parts:
    if is_image(p) and role == "user":
      url = p.get("image_url")
      url = url.get("url") if isinstance(url, dict) else url
      out.append({"type": "input_image", "image_url": url, "detail": "auto"})
    elif is_image(p):
      out.append({"type": "input_text", "text": "[image not shown]"})
    elif isinstance(p, dict):
      out.append({"type": "input_text", "text": str(p.get("text") or "")})
  return out


def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Converts Chat Completions messages into Responses API input items.

  Assistant turns produced by the Responses API are replayed using their saved
  output items (including encrypted reasoning). Each function call takes its id
  and name from the turn's stored tool call, and its arguments as
  `parse_arguments` rewrote them.

  Args:
    messages: Conversation messages in Chat Completions format.

  Returns:
    The `input` list for a Responses API call.
  """
  items = []
  for m in messages:
    if m["role"] != "assistant" and isinstance(m.get("content"), list):
      # the Responses API names its content parts input_text / input_image
      m = {**m, "content": response_parts(m["content"], m["role"])}
    if m["role"] == "tool":
      items.append({
          "type": "function_call_output",
          "call_id": m["tool_call_id"],
          "output": m["content"],
      })
    elif m["role"] != "assistant":
      items.append({"role": m["role"], "content": m["content"]})
    elif "output_items" in m:
      calls = iter(m.get("tool_calls") or [])
      for item in m["output_items"]:
        call = None
        if item.get("type") == "function_call":
          call = next(calls, None)
        if call:
          item = {
              **item,
              "call_id": call["id"],
              "name": call["function"]["name"],
              "arguments": call["function"]["arguments"],
          }
        items.append(item)
    else:
      if m.get("content"):
        items.append({"role": "assistant", "content": m["content"]})
      items += [
          {
              "type": "function_call",
              "call_id": c["id"],
              "name": c["function"]["name"],
              "arguments": c["function"]["arguments"],
          }
          for c in m.get("tool_calls") or []
      ]
  return items


def chat_usage(usage: Any) -> Any:
  """Returns Responses API `usage` in the shape `record` and `report` read.

  Args:
    usage: A Responses API usage object, or None.

  Returns:
    An object with `prompt_tokens`, `completion_tokens` and
    `prompt_tokens_details.cached_tokens`, as Chat Completions reports them, or
    None.
  """
  if usage is None:
    return None
  details = getattr(usage, "input_tokens_details", None)
  return types.SimpleNamespace(
      prompt_tokens=usage.input_tokens or 0,
      completion_tokens=usage.output_tokens or 0,
      prompt_tokens_details=types.SimpleNamespace(
          cached_tokens=getattr(details, "cached_tokens", 0) or 0
      ),
  )


def estimate_usd(usage: Any, cached: int) -> float:
  """Estimates one model call's cost in dollars at DEV_PRICES (dev budget).

  Args:
    usage: The call's usage object (Chat Completions shape).
    cached: Prompt tokens read from the cache.

  Returns:
    The cost; cache writes come from `cache_creation_input_tokens`, which
    LiteLLM passes through for Anthropic, else count as 0.
  """
  price_in, price_out, price_read, price_write = DEV_PRICES
  prompt = usage.prompt_tokens or 0
  written = getattr(usage, "cache_creation_input_tokens", 0) or 0
  fresh = max(prompt - cached - written, 0)
  return (
      fresh * price_in
      + cached * price_read
      + written * price_write
      + (usage.completion_tokens or 0) * price_out
  ) / 1e6


class MCPServer(taskbridge.MCPClient):
  """Client wrapper for a single task MCP server and its discovered tools."""

  def __init__(self, session: taskbridge.Session, spec: dict[str, Any]):
    super().__init__(session, spec["url"], client="custom-harness")
    self.name = spec["name"]
    self.tools: list[dict[str, Any]] = []

  async def start(self) -> None:
    """Initializes the MCP session and fetches the server's tool list."""
    await self.initialize()
    self.tools = await self.list_tools()

  async def call(self, name: str, arguments: dict[str, Any]) -> str:
    """Calls tool `name` on the MCP server and formats the result as text.

    Args:
      name: Unprefixed MCP tool name on this server.
      arguments: Tool input arguments dictionary.

    Returns:
      Formatted text output (prefixed with `error: ` if `isError` is set).
    """
    result = await self.call_tool(name, arguments)
    parts = []
    content = (
        result.get("content") if isinstance(result.get("content"), list) else []
    )
    for item in content:
      kind = item.get("type") if isinstance(item, dict) else None
      if kind == "text":
        parts.append(str(item.get("text", "")))
      elif kind == "resource":
        parts.append(json.dumps(item.get("resource"))[:TOOL_RESULT_CHARS])
      elif kind == "resource_link":  # its uri, name and mimeType
        parts.append(json.dumps(item)[:TOOL_RESULT_CHARS])
      else:
        parts.append(f"[{kind or 'unknown'} content not shown]")
    if not parts and result.get("structuredContent") is not None:
      parts.append(json.dumps(result["structuredContent"]))
    text = "\n".join(parts) or "(no content)"
    return f"error: {text}" if result.get("isError") else text


class Reply:
  """Accumulates a streamed chat-completion response and its tool calls."""

  def __init__(self):
    self.text, self.reasoning, self.calls, self.usage, self.finish = (
        "",
        "",
        {},
        None,
        None,
    )
    self.extra = {}  # fields beyond DELTA_FIELDS, sent back with the message
    self._by_index, self._by_id, self._last = {}, {}, None

  def add_call(self, part: Any) -> None:
    """Adds one streamed tool-call delta to the accumulated calls.

    Groups deltas by `index`, or by `id` when an endpoint omits or reuses
    `index`. Deltas with neither continue the most recent call unless
    `_another_call` detects a new call boundary. Preserves provider-specific
    extra fields on both the call and its `function`.

    Args:
      part: Streamed tool-call delta object from a completion chunk.
    """
    index, call_id = (
        getattr(part, "index", None),
        getattr(part, "id", None) or "",
    )
    function = getattr(part, "function", None)
    name = (getattr(function, "name", None) or "") if function else ""
    key = self._by_index.get(index) if index is not None else None
    if (
        key is not None
        and call_id
        and self.calls[key]["id"] not in ("", call_id)
    ):
      key = None
    if (
        key is not None
        and not call_id
        and name
        and self._another_call(self.calls[key], name)
    ):
      key = None
    if key is None and call_id:
      key = self._by_id.get(call_id)
    if (
        key is None
        and index is None
        and not call_id
        and self._last is not None
        and not (name and self._another_call(self.calls[self._last], name))
    ):
      key = self._last
    if key is None:
      key = len(self.calls)
      self.calls[key] = {
          "id": "",
          "name": "",
          "arguments": "",
          "extra": {},
          "function_extra": {},
      }
    if index is not None:
      self._by_index[index] = key
    if call_id:
      self._by_id[call_id] = key
    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    call["arguments"] += (
        (getattr(function, "arguments", None) or "") if function else ""
    )
    call["extra"] = merged(call["extra"], extra_fields(part, CALL_FIELDS))
    if function:
      call["function_extra"] = merged(
          call["function_extra"], extra_fields(function, FUNCTION_FIELDS)
      )
    self._last = key

  @staticmethod
  def _another_call(call: dict[str, Any], name: str) -> bool:
    """Checks whether a nameless-ID delta for `name` starts a new tool call.

    Returns `True` when `call` already has a function name and either `name`
    differs or `call["arguments"]` is already a complete JSON object.

    Args:
      call: Currently accumulating tool-call dictionary.
      name: Function name on the incoming delta.

    Returns:
      `True` if the delta begins a separate tool call, else `False`.
    """
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  def message(self) -> dict[str, Any]:
    """Builds the assistant message dict for the conversation history.

    Preserves provider-specific fields while stripping unsigned thinking blocks
    that Claude would reject.

    Returns:
      The formatted assistant message dictionary.
    """
    message = {**self.extra, "role": "assistant", "content": self.text or None}
    if self.calls:
      message["tool_calls"] = [
          {
              **c["extra"],
              "id": c["id"],
              "type": "function",
              "function": {
                  **c["function_extra"],
                  "name": c["name"],
                  "arguments": c["arguments"],
              },
          }
          for c in self.calls.values()
      ]
    if self.reasoning:
      message["reasoning_content"] = self.reasoning
    return drop_thinking(message, unless=signed)


class OutOfTime(Exception):  # pylint: disable=g-bad-exception-name
  """Raised when retrying a failed model call would exceed the time budget."""


class CutOff(asyncio.TimeoutError):  # pylint: disable=g-bad-exception-name
  """Raised when a streamed reply is cut off by its per-call deadline."""


class StreamBadRequest(openai.OpenAIError):  # pylint: disable=g-bad-exception-name
  """Raised when an SSE stream reports a non-retryable bad request error.

  OpenAI streams report errors via `type` and `code` strings (such as
  `invalid_request_error` or `context_length_exceeded`) instead of an HTTP 400
  status. Treating them as 400-equivalent allows `remedy()` to adjust the
  request rather than retrying it unchanged.
  """


# `type` or `code` values of an in-stream error that mark a bad request
BAD_REQUEST = frozenset({
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_value",
    "invalid_prompt",
})


def stream_error(error: Any) -> openai.OpenAIError:
  """Classifies an in-stream error object as a bad request or a truncated stream.

  Args:
    error: Error object or dict reported inside an SSE stream.

  Returns:
    `StreamBadRequest` if the error type, code, or message indicates an invalid
    request or context overflow; otherwise `StreamCut` so the call is retried.
  """
  def field(name: str) -> Any:
    if isinstance(error, dict):
      return error.get(name)
    return getattr(error, name, None)

  message = str(field("message") or "")
  named = {field("type"), field("code")} & BAD_REQUEST
  if named or CONTEXT_FULL.search(message):
    return StreamBadRequest(message)
  return StreamCut(f"the stream reported an error: {message}")


class StreamCut(openai.OpenAIError):  # pylint: disable=g-bad-exception-name
  """Raised when an SSE stream ends before reporting a finish reason.

  Indicates a dropped connection, proxy timeout, or transient in-stream error.
  The partial response is discarded and the call is retried.
  """


class BudgetStop(Exception):
  """Raised when the dev proxy refuses model calls at its run-wide spend cap."""


# what an Agent learns about the endpoint that a reviewer shares with it
LEARNED = ("token_limit", "responses", "output_ceiling", "context_window")


class Agent:
  """Manages the conversation, tool execution, and context compaction loop."""

  def __init__(
      self, session: taskbridge.Session, parent: Agent | None = None
  ):
    self.session = session
    self.parent = parent  # set on a reviewer: its calls count into the parent
    self.deadline: float | None = None  # a reviewer's own time limit
    self.tools = list(TOOLS)
    self.mcp: dict[str, tuple[MCPServer, dict[str, Any]]] = {}
    self.messages: list[dict[str, Any]] = []
    self.prompt_tokens = 0
    # Each call asks for output_limit(): output_ceiling (MAX_OUTPUT_TOKENS,
    # lowered by shrink_output when the endpoint refuses that many), or less
    # when the context window has less room beside the prompt.
    self.output_ceiling = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
    self.context_window: int | None = None  # learned from a context-full error
    self.max_output = self.output_ceiling  # the limit the last call asked for
    # max_tokens once an endpoint refuses this one
    self.token_limit = "max_completion_tokens"
    # empty once an endpoint refuses it
    self.effort = {"reasoning_effort": EFFORT} if EFFORT else {}
    # whether calls go to the Responses API rather than Chat Completions
    self.responses = MODEL.lower().startswith(RESPONSES_MODELS)
    self.finish_margin = FINISH_MARGIN_SEC
    self.deliverables: list[str] = []
    self.steps = 0  # tool rounds so far
    self.reviews = 0
    self.reminded = False
    self.final_asked = False  # whether FINAL_PROMPT was sent
    self.cut_empty = 0  # empty replies cut at the output limit so far
    self.total_time: float | None = None
    self.requests = 0  # successful model calls (dev budget)
    self.spent_usd = 0.0  # their estimated cost (dev budget)
    self.budget_warned = False
    self.mcp_note = ""  # the system prompt's section on the task's own tools
    self.verifies = 0  # reviewer rounds so far
    # images: the ones to show after this turn's tool results, the parts in the
    # history with their paths, and whether the endpoint refused images
    self.pending_images: list[tuple[str, str]] = []
    self.image_paths: dict[int, tuple[dict[str, Any], str]] = {}
    self.no_images = False

  def time_left(self) -> float | None:
    """Returns the seconds left: the task's, or a reviewer's own if shorter."""
    left = self.session.time_left()
    if self.deadline is None:
      return left
    own = self.deadline - time.monotonic()
    return own if left is None else min(left, own)

  def budget_used(self) -> float:
    """Returns the share of the dev budget used, or 0.0 when none is set."""
    used = []
    if DEV_MAX_REQUESTS > 0:
      used.append(self.requests / DEV_MAX_REQUESTS)
    if DEV_MAX_USD > 0:
      used.append(self.spent_usd / DEV_MAX_USD)
    return max(used, default=0.0)

  def strip_thinking(self, start: int = 0) -> int:
    """Drops Claude's thinking blocks from the assistant turns at `start` on.

    Claude binds a thinking block to every message before it, so after an
    earlier turn is edited the blocks after the edit must go (a trailing run of
    blocks can be removed; the ones before the edit stay valid).

    Returns:
      How many turns lost blocks.
    """
    n = 0
    for m in self.messages[start:]:
      if m.get("role") != "assistant":
        continue
      fields = m.get("provider_specific_fields")
      if m.get("thinking_blocks") or (
          isinstance(fields, dict) and fields.get("thinking_blocks")
      ):
        drop_thinking(m)
        n += 1
    return n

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

  async def run(self) -> str:
    """Runs the agent tool-calling loop until the task is complete.

    Returns:
      The final summary message produced by the agent.

    Raises:
      BudgetStop: If the dev proxy refused the task's first model call.
    """
    try:
      return await self.work()
    except BudgetStop:
      if self.requests == 0:
        raise  # the kit reports the trial as not started
      await self.session.log(
          f"stopped at the dev spend cap after {self.requests} requests"
      )
      # a summary call would be refused too
      return self.session.final_message or "(stopped: dev spend cap reached)"

  async def work(self) -> str:
    """Runs the tool-calling loop; `run` wraps it."""
    mcp = self.mcp_note = await self.connect_mcp()
    left = self.time_left()
    # time kept for the final summary: FINISH_MARGIN_SEC, or a quarter of a
    # short task's time
    self.finish_margin = (
        FINISH_MARGIN_SEC
        if left is None
        else min(FINISH_MARGIN_SEC, max(left, 0) / 4)
    )
    self.messages = [
        {
            "role": "system",
            "content": SYSTEM.format(
                workdir=self.session.workdir,
                mcp=mcp,
                minutes=int(left / 60) if left else "unlimited",
            ),
        },
        {"role": "user", "content": self.session.instruction},
    ]
    self.total_time = left
    self.deliverables = deliverable_paths(
        self.session.instruction or "", self.session.workdir
    )
    if self.deliverables:
      await self.session.log(f"deliverables: {self.deliverables}")
    if LINT:  # files newer than this marker are the ones the work changed
      try:
        await self.session.exec(f"touch {START_MARK}", 10)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if LEDGER:  # best effort: the task never fails because of the ledger
      try:
        await self.session.write_file(LEDGER_PATH, LEDGER_SCRIPT)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        await self.session.log(f"ledger not written: {str(exc)[:200]}")
    # head: the text of an answer cut off at the output limit
    nudges, head = 0, ""
    while True:
      left = self.time_left()
      if left is not None and left < self.finish_margin:
        return await self.finish("Time is almost up.")
      if self.budget_used() >= 1:
        await self.session.log(
            f"dev budget used up: {self.requests} requests,"
            f" ~${self.spent_usd:.2f}"
        )
        return await self.finish("The dev budget for this task is used up.")
      try:
        reply = await self.complete(head=head)
      except OutOfTime:
        return await self.finish(
            "Time is almost up, and the model is not answering."
        )
      # what it streamed is the answer if the summary call fails too
      except CutOff:
        return await self.finish("Time is almost up.")
      arguments = [parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        # A turn with neither (its output went to hidden reasoning, or a content
        # filter stopped it) is not sent back: endpoints refuse an assistant
        # message with null content and no tool calls.
        self.messages.append(reply.message())
      text = visible(head + reply.text)
      if text:
        self.session.final_message = text
      if not reply.calls:
        if visible(reply.text) and reply.finish == "length":
          # cut off at the output limit: ask for the rest, and reset the
          # empty-turn count
          nudges, head = 0, head + reply.text
          self.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token"
                  " output limit. Continue where it stopped, and put long"
                  " content in files with write_file rather than in a reply."
              ),
          })
          continue
        if (
            not visible(reply.text)
            and reply.finish == "length"
            and self.cut_empty < MAX_EMPTY_LENGTH
        ):
          # the output limit was spent before any answer or call: not an empty
          # turn, so it does not count towards ending the run
          self.cut_empty += 1
          await self.session.log(
              f"empty reply cut at the output limit ({self.cut_empty}/"
              f"{MAX_EMPTY_LENGTH}); asking to continue"
          )
          self.messages.append({"role": "user", "content": EMPTY_PROMPT})
          continue
        if visible(reply.text) or nudges >= 2:
          prompt = await self.before_finish()
          if prompt:
            nudges = 0
            self.messages.append({"role": "user", "content": prompt})
            continue
          if text and self.should_verify():
            report = await self.verify(text)
            if report and not passed(report):
              nudges, head = 0, ""
              self.messages.append({
                  "role": "user",
                  "content": fix_prompt(report),
              })
              continue
          left = self.time_left()
          if (
              FINAL_CHECK
              and not self.final_asked
              and len(text) < FINAL_MIN_CHARS
              and self.budget_used() < 1
              and (left is None or left >= self.finish_margin + 300)
          ):
            self.final_asked, nudges = True, 0
            await self.session.log("asking for the complete final answer")
            self.messages.append({"role": "user", "content": FINAL_PROMPT})
            continue
          return text or self.session.final_message
        nudges += 1  # only consecutive empty turns end the run
        self.messages.append({
            "role": "user",
            "content": (
                "Continue the task; when it is done, answer with "
                "your summary of the deliverables."
            ),
        })
        continue
      nudges, head = 0, ""
      await self.run_calls(reply, arguments)
      self.steps += 1
      if not self.reminded and self.steps >= WRITE_BY_STEP:
        ok, state = await self.deliverable_state()
        if not ok:
          self.reminded = True
          await self.session.log("deliverable still missing; reminding")
          self.messages[-1]["content"] += "\n\n" + MISSING_PROMPT.format(
              state=state
          )
        elif self.deliverables:
          self.reminded = True
      left = self.time_left()
      if left is not None:
        self.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
      if not self.budget_warned and self.budget_used() >= BUDGET_NOTICE_AT:
        self.budget_warned = True
        await self.session.log(
            f"dev budget notice: {self.requests} requests,"
            f" ~${self.spent_usd:.2f}"
        )
        self.messages[-1]["content"] += (
            "\n[Dev budget: about a quarter of the model budget for this task"
            " is left. If the deliverable is not written yet, write a complete"
            " one now, then spend the rest on the most valuable fixes.]"
        )
      self.attach_images()  # after the notes above, which end the last result
      if self.needs_compaction():
        await self.compact()

  async def run_calls(
      self, reply: Reply, arguments: list[dict[str, Any] | str]
  ) -> None:
    """Runs the tool calls of one assistant turn; appends one result each."""
    for call, args in zip(reply.calls.values(), arguments):
      result = (
          await self.run_tool(call["name"], args)
          if isinstance(args, dict)
          else args
      )
      if reply.finish == "length" and isinstance(args, str):
        result += (
            f" Your reply hit the {self.max_output}-token output limit; write"
            " large files in parts."
        )
      self.messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": result}
      )

  def needs_compaction(self) -> bool:
    """Returns whether the prompt, or the image data in it, is too large."""
    return (
        self.prompt_tokens > self.compact_at()
        or self.image_chars() > IMAGE_HISTORY_CHARS
    )

  async def before_finish(self) -> str:
    """Returns a prompt to keep working, or "" when the run may end.

    A missing deliverable always gets another round (while time allows); a
    complete one gets REVIEW_ROUNDS review rounds when over a third of the
    task's time is left.
    """
    left = self.time_left()
    if left is not None and left < self.finish_margin + 300:
      return ""
    if self.budget_used() >= 1:
      return ""
    ok, state = await self.deliverable_state()
    if not ok:
      if self.reviews >= REVIEW_ROUNDS + 3:
        return ""
      self.reviews += 1
      await self.session.log("finish refused: deliverable missing")
      return MISSING_PROMPT.format(state=state)
    # without a deadline (the real kit always sends one) there is time enough
    if self.reviews < REVIEW_ROUNDS and (
        left is None or (self.total_time and left > self.total_time / 3)
    ):
      self.reviews += 1
      await self.session.log("asking for a review round")
      minutes = "unlimited" if left is None else int(left // 60)
      if PROMPT_STYLE != "full":
        return REVIEW_PROMPT.format(
            minutes=minutes, state=state or "(no path given)"
        )
      return VERIFY_PROMPT.format(
          minutes=minutes,
          state=state or "(no path given in the task)",
          lint="\n".join(
              p for p in (await self.lint_report(), await self.ledger_report())
              if p
          ),
      )
    return ""

  def should_verify(self) -> bool:
    """Returns whether a reviewer with a fresh context should check the work.

    Needs VERIFY_ROUNDS left, some dev budget, and time: more than a quarter of
    the task's time and ten minutes beyond the time kept for the final summary.
    """
    if (
        VERIFY_ROUNDS <= 0
        or self.verifies >= VERIFY_ROUNDS
        or self.budget_used() >= 1
    ):
      return False
    left = self.time_left()
    return left is None or (
        left > (self.total_time or 0) / 4 and left > self.finish_margin + 600
    )

  async def verify(self, answer: str) -> str:
    """Has a reviewer that has not seen the work's history check the deliverable.

    The reviewer is a child `Agent` with its own conversation, the task, the
    final answer and the deliverable's state as its first message, the same
    tools and settings, and a share of the time. Its calls count into this
    agent's request and dollar totals.

    Args:
      answer: The worker's final answer.

    Returns:
      The reviewer's report ("PASS", or a numbered list of gaps), or "" when it
      failed to give one (an API error, no time).

    Raises:
      BudgetStop: If the dev proxy refused a call at its spend cap.
    """
    self.verifies += 1
    before = self.requests
    await self.session.log(f"verifier round {self.verifies} started")
    report, child = "", None
    try:
      _, state = await self.deliverable_state()
      lint = await self.lint_report()
      left = self.time_left()
      budget = None if left is None else min(left / 4, 3600)
      child = self.reviewer(budget)
      child.messages = [
          {
              "role": "system",
              "content": VERIFIER_SYSTEM.format(
                  workdir=self.session.workdir,
                  mcp=self.mcp_note,
                  minutes="unlimited" if budget is None else int(budget / 60),
                  steps=VERIFY_MAX_STEPS,
              ),
          },
          {
              "role": "user",
              "content": VERIFIER_TASK.format(
                  task=self.session.instruction,
                  answer=answer,
                  state=state or "(no path given in the task)",
                  lint=lint,
              ),
          },
      ]
      report = await child.review_loop()
    except (BudgetStop, taskbridge.Cancelled, asyncio.CancelledError):
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      # an optional check must not end the run
      await self.session.log(
          f"verifier failed: {type(exc).__name__}: {str(exc)[:200]}"
      )
    finally:
      if child is not None:
        await self.adopt(child)
    used = f"{self.requests - before} requests"
    if passed(report):
      await self.session.log(f"verifier: PASS ({used})")
    elif report:
      await self.session.log(f"verifier: {gap_count(report)} gaps ({used})")
    else:
      await self.session.log(f"verifier: no report ({used})")
    return report

  def reviewer(self, budget: float | None) -> Agent:
    """Returns a child Agent for a review: its own messages, this one's rest.

    Args:
      budget: Seconds the review may take, or None for no limit of its own.
    """
    child = Agent(self.session, parent=self)
    child.tools = list(self.tools)
    child.mcp = self.mcp
    child.mcp_note = self.mcp_note
    child.effort = dict(self.effort)
    child.no_images = self.no_images
    for name in LEARNED:
      setattr(child, name, getattr(self, name))
    child.requests, child.spent_usd = self.requests, self.spent_usd
    child.finish_margin = self.finish_margin
    if budget is not None:
      child.deadline = time.monotonic() + budget
      child.finish_margin = min(self.finish_margin, budget / 4)
    return child

  async def adopt(self, child: Agent) -> None:
    """Takes over what a reviewer learned about the endpoint."""
    for name in LEARNED:
      setattr(self, name, getattr(child, name))
    self.effort = dict(child.effort)
    if child.no_images and not self.no_images:
      self.disable_images()
      await self.session.log("images off here too: the reviewer's were refused")

  async def review_loop(self) -> str:
    """Runs a reviewer's conversation (`messages` is set) up to its limits.

    Stops after VERIFY_MAX_STEPS tool rounds, or when its own time is nearly
    used up; then one last call without tools asks for the report.

    Returns:
      The report, or "" if the review failed or the dev budget ran out.

    Raises:
      BudgetStop: If the dev proxy refused a call at its spend cap.
    """
    empties = 0
    while True:
      left = self.time_left()
      if self.budget_used() >= 1:
        return ""
      if self.steps >= VERIFY_MAX_STEPS or (
          left is not None and left < self.finish_margin
      ):
        return await self.review_report()
      try:
        reply = await self.complete()
      except (OutOfTime, CutOff, openai.OpenAIError) as exc:
        await self.session.log(
            f"verifier: model call failed ({str(exc)[:200]})"
        )
        return ""
      arguments = [parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        self.messages.append(reply.message())
      if not reply.calls:
        text = visible(reply.text)
        if text:
          return text
        empties += 1
        if empties > 2:
          return ""
        self.messages.append({
            "role": "user",
            "content": (
                "Continue the review; when it is done, answer with your report."
            ),
        })
        continue
      empties = 0
      await self.run_calls(reply, arguments)
      self.steps += 1
      left = self.time_left()
      if left is not None:
        self.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
      self.attach_images()
      if self.needs_compaction():
        await self.compact()

  async def review_report(self) -> str:
    """Asks the reviewer for its report in a last call without tools."""
    self.messages.append({"role": "user", "content": VERIFIER_STOP})
    left = self.time_left()
    reserve = (
        0 if left is None else left - max(5, taskbridge.time_share(left, 30))
    )
    try:
      reply = await self.complete(tool_choice="none", reserve=reserve)
    except (OutOfTime, CutOff, openai.OpenAIError):
      return ""
    return visible(reply.text)

  async def lint_report(self) -> str:
    """Returns the automatic checks of the deliverable for the review prompt.

    Runs LINT_SCRIPT on the deliverable paths the task named, and lists the
    files the work created or changed outside /tmp. Any failure just leaves the
    part out.

    Returns:
      The report text, or "" when LINT is off or there is nothing to say.
    """
    if not LINT:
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
    if not LEDGER:
      return ""
    try:
      result = await self.session.exec(
          f"python3 {LEDGER_PATH} gaps --if-entries", 60
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.session.log(f"ledger skipped: {str(exc)[:200]}")
      return ""
    if result.get("exit_code") != 0 or result.get("timed_out"):
      return ""
    out = (result.get("output") or "").strip()[:3500]
    if not out:
      return ""
    return (
        f"Your requirements ledger (python3 {LEDGER_PATH} gaps) shows:\n{out}\n"
        "Close every gap: check what has no evidence, fix what fails, and"
        " record the missing requirements and checks.\n"
    )

  async def run_lint(self) -> str | None:
    """Runs LINT_SCRIPT in the container on the deliverables.

    Returns:
      The script's findings ("" when clean), or None if it could not run.
    """
    try:
      await self.session.write_file(LINT_PATH, LINT_SCRIPT)
      paths = " ".join(shlex.quote(p) for p in self.deliverables)
      result = await self.session.exec(f"python3 {LINT_PATH} {paths}", 60)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.session.log(f"lint skipped: {str(exc)[:200]}")
      return None
    if result.get("exit_code") != 0 or result.get("timed_out"):
      await self.session.log("lint skipped: the script did not run cleanly")
      return None
    return (result.get("output") or "").strip()[:3500]

  async def changed_files(self) -> str:
    """Lists files changed since the work began, outside /tmp (at most 80)."""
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
          f" {START_MARK} -not -path '/tmp/*' -not -path '*/node_modules/*'"
          " -not -path '*/.cache/*' -not -path '*/__pycache__/*' 2>/dev/null"
          " | sort -u | head -80",
          30,
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await self.session.log(f"changed-files list skipped: {str(exc)[:200]}")
      return ""
    return (result.get("output") or "").strip()[:4000]

  async def finish(self, why: str) -> str:
    """Prompts the model for a final summary without tools when time is up.

    Args:
      why: Reason string prepended to the wrap-up prompt.

    Returns:
      The final summary text, falling back to `self.session.final_message`.
    """
    self.messages.append({
        "role": "user",
        "content": (
            f"{why} Stop working now and answer with your final "
            "summary: what you delivered, where, and the key results."
        ),
    })
    left = self.time_left()
    # the summary call gets taskbridge.time_share(left, 30) seconds, and at
    # least 5
    reserve = (
        0 if left is None else left - max(5, taskbridge.time_share(left, 30))
    )
    try:
      text = visible(
          (
              await self.complete(tool_choice="none", reserve=reserve, head="")
          ).text
      )
    except (CutOff, openai.OpenAIError, OutOfTime, BudgetStop):
      text = ""
    return text or self.session.final_message

  async def connect_mcp(self) -> str:
    """Connects to the task's MCP servers and registers their tools.

    Exposes a small set of MCP tools directly as OpenAI functions; for larger
    tool sets, lists their names in the system prompt and exposes `mcp_find`
    and `mcp_call`.

    Returns:
      The system-prompt section describing the available MCP tools.
    """
    for spec in self.session.mcp_servers:
      server = MCPServer(self.session, spec)
      try:
        await server.start()
      except (taskbridge.TaskError, RuntimeError, ValueError) as exc:
        await self.session.log(f"MCP server {server.name} unavailable: {exc}")
        continue
      for t in server.tools:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server.name}__{t['name']}")
        self.mcp[unique_name(name, self.mcp)] = (server, t)
      await self.session.log(
          f"MCP server {server.name}: {len(server.tools)} tools"
      )
    if not self.mcp:
      return ""
    functions = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (t.get("description") or t["name"])[:1024],
                "parameters": (
                    {
                        k: v
                        for k, v in (t.get("inputSchema") or {}).items()
                        if k != "$schema"
                    }
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for name, (_, t) in self.mcp.items()
    ]
    if (
        len(json.dumps(functions)) <= DIRECT_MCP_CHARS
        and len(self.tools) + len(functions) <= MAX_TOOLS
    ):
      self.tools += functions
      return MCP_DIRECT
    self.tools += MCP_TOOLS
    servers: dict[str, list[str]] = {}
    for name, (server, _) in self.mcp.items():
      servers.setdefault(server.name, []).append(name)
    return MCP_CATALOG.format(
        catalog="\n".join(
            f"{s}: {', '.join(names)}" for s, names in servers.items()
        )
    )

  def find_mcp(self, query: str) -> str:
    """Finds MCP tools matching `query` and formats their schemas.

    Returns as many matching tool schemas as fit within `TOOL_RESULT_CHARS`
    (always at least one, without truncating any individual schema).

    Args:
      query: Tool name or search keywords.

    Returns:
      Formatted descriptions and JSON parameter schemas of matching tools.
    """
    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]

    def score(item):
      name, (_, t) = item
      text = f"{name} {t.get('description') or ''}".lower()
      return (
          (query == name) * 100
          + sum(w in name.lower() for w in words) * 3
          + sum(w in text for w in words)
      )

    best = [
        item
        for item in sorted(self.mcp.items(), key=score, reverse=True)[:8]
        if score(item) > 0
    ]
    if not best:
      return (
          f"no tool matches {query!r}; the names are listed in the system"
          " prompt"
      )
    found = [
        f"{name}: {(t.get('description') or '')[:400]}\nparameters:"
        f" {json.dumps(t.get('inputSchema') or {})}"
        for name, (_, t) in best
    ]
    while len(found) > 1 and len("\n\n".join(found)) > TOOL_RESULT_CHARS:
      found.pop()
    return "\n\n".join(found)

  async def complete(
      self,
      tool_choice: str = "auto",
      reserve: float | None = None,
      head: str | None = None,
  ) -> Reply:
    """Streams one model completion with retries and context-limit recovery.

    Stops streaming `reserve` seconds before the task deadline. Automatically
    adapts token limit parameters, shrinks output ceilings, or compacts the
    conversation when the endpoint reports a context-length error.

    Args:
      tool_choice: OpenAI `tool_choice` value (`"auto"` or `"none"`).
      reserve: Seconds before the task deadline at which to cut off the call.
      head: Prefix text from a prior length-truncated reply, if continuing.

    Returns:
      The completed `Reply` object.

    Raises:
      OutOfTime: If a transient error occurs and there is not enough time left
        to wait and retry.
      CutOff: If the response is still streaming when `reserve` is reached.
      openai.APIError: If a non-retryable API error occurs or retries are
        exhausted.
      StreamCut: If every stream, retries included, ends without a finish
        reason.
    """
    reserve = self.finish_margin if reserve is None else reserve
    waits = iter(RETRY_WAITS)
    while True:
      try:
        reply = await self.stream(self.messages, tool_choice, reserve, head)
        if reply.finish is None:
          raise StreamCut("the stream ended without a finish reason")
        await self.record(reply)
        return reply
      except openai.APIStatusError as exc:
        if exc.status_code == 400 and await self.recover(str(exc)):
          continue
        if exc.status_code == 429 and SPEND_CAP.search(str(exc)):
          await self.session.log(f"model call refused: {str(exc)[:300]}")
          raise BudgetStop(str(exc)[:300]) from exc
        if not (exc.status_code in (408, 409, 429) or exc.status_code >= 500):
          raise
        failure = exc
      except StreamBadRequest as exc:
        if await self.recover(str(exc)):
          continue
        raise
      # a connection error, a timeout, or a stream that errored or ended early
      except (openai.APIError, StreamCut) as exc:
        failure = exc
      wait = next(waits, None)
      left = self.time_left()
      if wait is None:
        # A busy or failing endpoint is retried for as long as the task has time: giving up
        # here ends the task with nothing delivered. Without a deadline, stop after the list.
        if left is None:
          raise failure
        wait = RETRY_WAITS[-1]
      if left is not None and left - wait < reserve:
        await self.session.log(
            f"model call failed ({str(failure)[:300]}); no time left to wait"
            f" {wait}s"
        )
        raise OutOfTime(str(failure)[:300]) from failure
      await self.session.log(
          f"model call failed ({str(failure)[:300]}); again in {wait}s"
      )
      await asyncio.sleep(wait)

  async def recover(self, error: str) -> bool:
    """Changes the request after a bad request, if anything can be changed.

    The rules of `remedy` first; when none applies and the conversation holds
    images, the endpoint may be refusing them (`reject_images`). That last
    resort works once: afterwards no image is left to blame.

    Args:
      error: The error message returned by a 400 response or stream failure.

    Returns:
      True if the next request differs from the one refused.
    """
    return await self.remedy(error) or await self.reject_images(error)

  async def remedy(self, error: str) -> bool:
    """Adjusts request parameters for the next call after a bad request.

    Args:
      error: The error message returned by a 400 response or stream failure.

    Returns:
      True if the request parameters were adjusted and the call can be retried.
    """
    if THINKING_UNBOUND.search(error):
      n = self.strip_thinking()
      await self.session.log(f"thinking blocks unbound; dropped them from {n} turns")
      return n > 0
    if CONTEXT_FULL.search(error):
      # The conversation does not fit. Try in this order:
      # 1. fewer output tokens, when the error shows that alone makes room
      #    (restored as the prompt shrinks);
      # 2. compact() what the model has already read;
      # 3. fewer output tokens anyway, when the error did not give the
      #    prompt's size;
      # 4. cut_unread(), the tool results the model has not read yet.
      sent, measured = self.max_output, self.learn_context(error)
      if (
          measured
          and self.room() >= MIN_OUTPUT
          and self.output_limit() < sent
      ):
        return True
      return bool(
          await self.compact(force=True)
          or (not measured and self.output_limit() < sent)
          or self.cut_unread()
      )
    return (
        self.use_responses(error)
        or self.use_max_tokens(error)
        or self.drop_effort(error)
        or self.shrink_output(error)
    )

  def use_responses(self, error: str) -> bool:
    """Switches to the Responses API if a Chat Completions 400 points there.

    Args:
      error: Error message string from a 400 `APIStatusError`.

    Returns:
      `True` if calls now go to the Responses API.
    """
    if self.responses or not RESPONSES_ONLY.search(error):
      return False
    self.responses = True
    return True

  def use_max_tokens(self, error: str) -> bool:
    """Switches to `max_tokens` if `error` rejects `max_completion_tokens`.

    Args:
      error: Error message string from a 400 `APIStatusError`.

    Returns:
      `True` if the token limit parameter was switched to `max_tokens`.
    """
    if (
        self.token_limit != "max_completion_tokens"
        or "max_completion_tokens" not in error
        or not UNSUPPORTED.search(error)
    ):
      return False
    self.token_limit = "max_tokens"
    return True

  def drop_effort(self, error: str) -> bool:
    """Stops sending `reasoning_effort` once an endpoint refuses it.

    A model without reasoning, or a server that does not know the parameter,
    answers `400` naming it (`reasoning.effort` on the Responses API).

    Args:
      error: Error message string from a 400 `APIStatusError`.

    Returns:
      `True` if `reasoning_effort` was being sent and is now dropped.
    """
    if not self.effort or not re.search(r"reasoning[._]effort", error):
      return False
    self.effort = {}
    return True

  def shrink_output(self, error: str) -> bool:
    """Lowers `output_ceiling` when `error` indicates a smaller output limit.

    Args:
      error: Error message string from a 400 `APIStatusError`.

    Returns:
      `True` if `output_ceiling` was reduced, else `False`.
    """
    if UNSUPPORTED.search(error):
      return False
    limit = re.search(r"(\d+)\s*\(exclusive\)", error)
    stated = re.search(
        r"at most (\d+)|(\d+), which is the maximum|maximum (?:allowed"
        r" )?(?:number of )?(?:output|"
        r"completion) tokens (?:is |of )?(\d+)",
        error,
        re.I,
    )
    if limit:
      new = int(limit.group(1)) - 1
    elif stated:
      new = int(next(g for g in stated.groups() if g))
    elif re.search(
        r"max_?(completion_)?tokens|maxOutputTokens|output tokens", error, re.I
    ):
      new = self.max_output // 2
    else:
      return False
    if new >= self.max_output or new < MIN_OUTPUT:
      return False
    self.output_ceiling = new
    return True

  def learn_context(self, error: str) -> bool:
    """Extracts context window and prompt token counts from `error`.

    Args:
      error: Error message string from a context-length `APIStatusError`.

    Returns:
      `True` if both `context_window` and `prompt_tokens` are now known.
    """
    window, prompt = WINDOW_RE.search(error), PROMPT_RE.search(error)
    if window:
      self.context_window = int(next(g for g in window.groups() if g))
    if prompt:
      self.prompt_tokens = int(next(g for g in prompt.groups() if g))
    return bool(prompt and self.context_window)

  def room(self) -> int | None:
    """Returns remaining output token capacity in the known context window.

    Returns:
      Available tokens beside the prompt, or `None` if the window size is
      unknown.
    """
    return (
        self.context_window - self.prompt_tokens - CONTEXT_MARGIN
        if self.context_window
        else None
    )

  def output_limit(self) -> int:
    """Computes the max output tokens to request on the next completion call.

    Returns:
      `output_ceiling`, clamped down to `room()` when known (never below
      `MIN_OUTPUT`).
    """
    room = self.room()
    return (
        self.output_ceiling
        if room is None
        else max(MIN_OUTPUT, min(self.output_ceiling, room))
    )

  def compact_at(self) -> int:
    """Returns the prompt token threshold at which to trigger compaction.

    Returns:
      `COMPACT_AT_TOKENS`, or a lower threshold when the known context window
      requires more room for output.
    """
    if not self.context_window:
      return COMPACT_AT_TOKENS
    room = min(self.output_ceiling, self.context_window // 2)
    return max(
        self.context_window // 4,
        min(COMPACT_AT_TOKENS, self.context_window - room - CONTEXT_MARGIN),
    )

  def estimate_prompt_tokens(self) -> int:
    """Estimates prompt token count at four JSON characters per token.

    Skips `output_items`, which repeat a Responses API turn's text and calls
    plus encrypted reasoning whose length does not track its token count. An
    image counts IMAGE_TOKENS, whatever the length of its data.

    Returns:
      Estimated number of tokens in `self.messages`.
    """
    chars, images = 0, 0
    for m in self.messages:
      m = {k: v for k, v in m.items() if k != "output_items"}
      if isinstance(m.get("content"), list):
        images += sum(is_image(p) for p in m["content"])
        m["content"] = [p for p in m["content"] if not is_image(p)]
      chars += len(json.dumps(m))
    return chars // 4 + images * IMAGE_TOKENS

  async def stream(
      self,
      messages: list[dict[str, Any]],
      tool_choice: str,
      reserve: float,
      head: str | None = None,
  ) -> Reply:
    """Streams a single chat completion call up to `reserve` seconds before end.

    If `head` is provided and the stream is cut off or cancelled, updates
    `self.session.final_message` with `visible(head + reply.text)`.

    Args:
      messages: Conversation message list to send.
      tool_choice: OpenAI `tool_choice` setting (`"auto"` or `"none"`).
      reserve: Seconds to hold back before the session deadline.
      head: Prefix text from an earlier truncated response, or `None`.

    Returns:
      The accumulated `Reply` instance.

    Raises:
      CutOff: If the stream times out at `left - reserve`.
      asyncio.CancelledError: If the task is cancelled during streaming.
    """
    left = self.time_left()
    self.max_output = self.output_limit()
    reply = Reply()

    async def read():
      if self.responses:
        await self.respond(reply, messages, tool_choice)
        return
      stream = await client.chat.completions.create(
          model=MODEL,
          messages=marked(messages),
          tools=self.tools,
          tool_choice=tool_choice,
          stream=True,
          stream_options={"include_usage": True},
          **self.effort,
          **{self.token_limit: self.max_output},
      )
      async for chunk in stream:
        reply.usage = chunk.usage or reply.usage
        if not chunk.choices:
          continue
        delta = chunk.choices[0].delta
        reply.finish = chunk.choices[0].finish_reason or reply.finish
        reply.text += delta.content or ""
        reply.reasoning += (
            getattr(delta, "reasoning_content", None)
            or getattr(delta, "reasoning", None)
            or ""
        )
        reply.extra = merged(reply.extra, extra_fields(delta, DELTA_FIELDS))
        for part in delta.tool_calls or []:
          reply.add_call(part)

    try:
      await asyncio.wait_for(read(), None if left is None else left - reserve)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
      if head is not None:
        self.session.final_message = (
            visible(head + reply.text) or self.session.final_message
        )
      if isinstance(exc, asyncio.CancelledError):
        raise
      raise CutOff() from None
    except openai.APIError as exc:
      # the SDK raises an error sent inside a chat stream as an APIError
      said = {
          "message": getattr(exc, "message", None) or str(exc),
          "type": getattr(exc, "type", None),
          "code": getattr(exc, "code", None),
      }
      if isinstance(exc, openai.APIStatusError) or isinstance(
          stream_error(said), StreamCut
      ):
        raise
      raise StreamBadRequest(said["message"]) from exc
    for n, call in reply.calls.items():
      call["id"] = call["id"] or f"call_{n}_{len(self.messages)}"
      # some open models leak chat-template tokens into it
      call["name"] = call["name"].split("<|")[0].strip()
    return reply

  async def respond(
      self, reply: Reply, messages: list[dict[str, Any]], tool_choice: str
  ) -> None:
    """Streams a single Responses API call into `reply`.

    Keeps the conversation in Chat Completions format and converts it on each
    call via `response_input`. Because `store=False`, each response's output
    items (including encrypted reasoning) are saved and echoed back on
    subsequent turns. If the stream ends before `response.completed` or
    `response.incomplete`, `reply.finish` remains `None` so the call is retried.

    Args:
      reply: The `Reply` to populate as events arrive.
      messages: Conversation message list to send.
      tool_choice: `"auto"` or `"none"`.

    Raises:
      StreamCut: If the stream reports a transient error.
      StreamBadRequest: If the stream reports a non-retryable bad request.
    """
    effort = self.effort.get("reasoning_effort")
    stream = await client.responses.create(
        model=MODEL,
        input=response_input(messages),
        tools=[
            {"type": "function", **t["function"], "strict": False}
            for t in self.tools
        ],
        tool_choice=tool_choice,
        stream=True,
        store=False,
        include=["reasoning.encrypted_content"],
        max_output_tokens=self.max_output,
        **({"reasoning": {"effort": effort}} if effort else {}),
    )
    async for event in stream:
      kind = getattr(event, "type", "")
      if kind == "response.output_text.delta":
        reply.text += event.delta or ""
      elif kind in ("error", "response.failed"):
        raise stream_error(
            getattr(getattr(event, "response", None), "error", None) or event
        )
      elif kind in ("response.completed", "response.incomplete"):
        done = event.response
        items = [i.model_dump(exclude_none=True) for i in done.output or []]
        reply.extra = {"output_items": items}
        reply.text = "".join(
            part.get("text", "")
            for item in items
            if item.get("type") == "message"
            for part in item.get("content") or []
            if part.get("type") == "output_text"
        )
        for item in items:
          if item.get("type") == "function_call":
            reply.calls[len(reply.calls)] = {
                "id": item.get("call_id") or "",
                "name": item.get("name") or "",
                "arguments": item.get("arguments") or "",
                "extra": {},
                "function_extra": {},
            }
        reply.usage = chat_usage(done.usage)
        reason = getattr(done.incomplete_details, "reason", None)
        if kind == "response.completed":
          reply.finish = "tool_calls" if reply.calls else "stop"
        else:
          reply.finish = reason if reason == "content_filter" else "length"

  async def record(self, reply: Reply) -> None:
    """Updates `prompt_tokens` from `reply` and reports token usage.

    Args:
      reply: Completed `Reply` from `stream()`.
    """
    if reply.usage is None:
      self.prompt_tokens = self.estimate_prompt_tokens()
      await self.report(reply)
      return
    self.prompt_tokens = reply.usage.prompt_tokens or 0
    await self.report(reply)

  async def report(self, reply: Reply) -> None:
    """Reports token usage from `reply` to the evaluator session if present.

    Args:
      reply: Completed `Reply` whose `usage` should be reported.
    """
    usage = reply.usage
    self.requests += 1  # counted even when the endpoint sent no usage
    if self.parent:  # a reviewer's calls count against the same dev budget
      self.parent.requests += 1
    if usage is None:
      return
    cached = (
        getattr(
            getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0
        )
        or 0
    )
    cost = estimate_usd(usage, cached)
    self.spent_usd += cost
    if self.parent:
      self.parent.spent_usd += cost
    await self.session.usage(
        MODEL, usage.prompt_tokens or 0, usage.completion_tokens or 0, cached
    )

  async def run_tool(self, name: str, args: dict[str, Any]) -> str:
    """Dispatches a tool call by `name` and returns its clipped text output.

    Args:
      name: Tool function name (`bash`, `read_file`, `write_file`, `edit_file`,
        `mcp_find`, `mcp_call`, or a direct MCP tool name).
      args: Parsed tool arguments dictionary.

    Returns:
      The tool output or error string.
    """
    await self.session.log(f"{name} {json.dumps(args)[:400]}")
    try:
      if name == "mcp_call":
        name, args = str(args.get("tool", "")), args.get("arguments") or {}
        args = json.loads(args) if isinstance(args, str) else args
        if name not in self.mcp:
          return f"error: no tool named {name!r}; use mcp_find"
      if name in self.mcp:
        server, t = self.mcp[name]
        return clip(await server.call(t["name"], args))
      if name == "mcp_find":
        return self.find_mcp(str(args.get("query", "")))
      handler = {
          "bash": self.bash,
          "read_file": self.read_file,
          "write_file": self.write_file,
          "edit_file": self.edit_file,
          **({"view_image": self.view_image} if IMAGES else {}),
      }.get(name)
      return (
          clip(await handler(**args))
          if handler
          else f"error: there is no tool named {name}"
      )
    except taskbridge.TaskError as exc:
      return f"error: {exc}"
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
    ) as exc:
      return f"error: {type(exc).__name__}: {exc}"

  def path(self, path: str) -> str:
    """Resolves `path` relative to `self.session.workdir` if not absolute.

    Args:
      path: Absolute or workdir-relative file path.

    Returns:
      The resolved container path string.
    """
    return (
        path
        if path.startswith("/")
        else posixpath.join(self.session.workdir, path)
    )

  async def bash(self, command: str, timeout_sec: int = 120) -> str:
    """Executes `command` with bash in the task container.

    Args:
      command: Shell command string to run.
      timeout_sec: Timeout in seconds, cut to end before the time kept for the
        final summary.

    Returns:
      Formatted exit code and command output string.
    """
    cap = int(self.session.limits.get("exec_timeout_sec") or 600)
    left = self.time_left()
    if left is not None:
      cap = min(cap, max(1, int(left - self.finish_margin)))
    result = await self.session.exec(
        command, taskbridge.positive_int(timeout_sec, 120, cap)
    )
    note = " (timed out)" if result.get("timed_out") else ""
    return (
        "exit code"
        f" {result['exit_code']}{note}\n{result['output'] or '(no output)'}"
    )

  async def read_file(self, path: str) -> str:
    """Reads a UTF-8 text file from `path` in the task container.

    Args:
      path: File path inside the task container.

    Returns:
      Decoded file contents, or a notice if the file is binary or empty.
    """
    data = await self.session.read_file(self.path(path))
    if b"\0" in data[:8192]:
      return (
          f"{path} is a binary file ({len(data)} bytes); inspect it with bash"
          " (python3, unzip -l, ...)"
      )
    return data.decode("utf-8", "replace") or "(empty file)"

  async def write_file(
      self, path: str, content: str, append: bool = False
  ) -> str:
    """Writes or appends `content` to `path` in the task container.

    Args:
      path: Destination file path inside the task container.
      content: Text content to write.
      append: Whether to append to the file instead of overwriting.

    Returns:
      Confirmation string with the resulting file size in bytes.
    """
    size = await self.session.write_file(
        self.path(path), content, append=bool(append)
    )
    return f"{path} now holds {size} bytes"

  async def edit_file(
      self, path: str, old_text: str, new_text: str, replace_all: bool = False
  ) -> str:
    """Replaces `old_text` with `new_text` in `path` inside the task container.

    Args:
      path: Target file path inside the task container.
      old_text: Substring to search for.
      new_text: Replacement string.
      replace_all: Whether to replace all occurrences instead of requiring one.

    Returns:
      Confirmation string or an error message if `old_text` is missing or
      ambiguous.
    """
    text = (await self.session.read_file(self.path(path))).decode("utf-8")
    count = text.count(old_text) if old_text else 0
    if count == 0:
      return f"error: old_text was not found in {path}"
    if count > 1 and not replace_all:
      return (
          f"error: old_text occurs {count} times in {path}; add context to make"
          " it unique, or set replace_all"
      )
    await self.session.write_file(
        self.path(path),
        text.replace(old_text, new_text, -1 if replace_all else 1),
    )
    return f"replaced {count if replace_all else 1} occurrence(s) in {path}"

  async def view_image(self, path: str) -> str:
    """Prepares an image file to be shown after this turn's tool results.

    Args:
      path: Image file path inside the task container.

    Returns:
      The tool result: what will be shown, or an error message.
    """
    if self.no_images:
      return IMAGE_REFUSED
    if len(self.pending_images) >= MAX_TURN_IMAGES:
      return (
          f"error: at most {MAX_TURN_IMAGES} images are shown per turn; call"
          f" view_image for {path} in a later turn"
      )
    path = self.path(path)
    try:
      data = await self.session.read_file(path)
    except (taskbridge.TaskError, OSError) as exc:
      return f"error: {exc}"
    if not data:
      return f"error: {path} is empty"
    if len(data) > IMAGE_MAX_FILE:
      return (
          f"error: {path} is {len(data) // 1_000_000} MB, over the"
          f" {IMAGE_MAX_FILE // 1_000_000} MB limit; downscale it with code"
          " first"
      )
    made = await asyncio.to_thread(prepare_image, data)
    if isinstance(made, str):
      return f"{made} ({path})"
    encoded, mime, note = made
    uri = f"data:{mime};base64,{base64.b64encode(encoded).decode('ascii')}"
    if (
        sum(len(u) for _, u in self.pending_images) + len(uri)
        > IMAGE_TURN_CHARS
    ):
      return (
          f"error: too much image data for one turn; call view_image for {path}"
          " in a later turn"
      )
    self.pending_images.append((path, uri))
    return f"Image {path} ({note}) is shown in the next message."

  def attach_images(self) -> None:
    """Appends the images this turn's view_image calls prepared, if any.

    One user message after all the tool results (and the notes appended to the
    last of them): a text part naming the files, then one image part each.
    """
    if not self.pending_images:
      return
    shown, self.pending_images = self.pending_images, []
    parts: list[dict[str, Any]] = [{
        "type": "text",
        "text": "Images you asked to see: "
        + ", ".join(path[:300] for path, _ in shown),
    }]
    for path, uri in shown:
      part = {"type": "image_url", "image_url": {"url": uri}}
      self.image_paths[id(part)] = (part, path)
      parts.append(part)
    self.messages.append({"role": "user", "content": parts})

  def image_parts(self) -> list[tuple[int, int]]:
    """Returns (message index, part index) of every image in the history."""
    found = [
        (i, j)
        for i, m in enumerate(self.messages)
        if isinstance(m.get("content"), list)
        for j, part in enumerate(m["content"])
        if is_image(part)
    ]
    if len(self.image_paths) > len(found):  # forget the ones that are gone
      present = {id(self.messages[i]["content"][j]) for i, j in found}
      self.image_paths = {
          k: v for k, v in self.image_paths.items() if k in present
      }
    return found

  def image_size(self, i: int, j: int) -> int:
    """Returns the characters of the data of one image part in the history."""
    url = self.messages[i]["content"][j].get("image_url")
    return len(url.get("url") or "") if isinstance(url, dict) else 0

  def image_chars(self) -> int:
    """Returns the characters of image data in the history."""
    return sum(self.image_size(i, j) for i, j in self.image_parts())

  def swap_images(
      self, parts: list[tuple[int, int]], note: Any
  ) -> int | None:
    """Replaces the image parts at `parts` with text parts.

    Args:
      parts: (message index, part index) pairs from `image_parts`.
      note: Function from an image's file path to the replacement text.

    Returns:
      The index of the first message changed, or None if there was none.
    """
    for i, j in parts:
      part = self.messages[i]["content"][j]
      path = self.image_paths.pop(id(part), (None, "an image"))[1]
      self.messages[i]["content"][j] = {"type": "text", "text": note(path)}
    return min((i for i, _ in parts), default=None)

  def drop_old_images(self) -> int:
    """Replaces all but the newest KEEP_IMAGES images with a text note.

    Fewer are kept if the data of those would exceed IMAGE_HISTORY_CHARS. As
    after any edit of an earlier message, the thinking blocks from the first
    edited message on are dropped.

    Returns:
      How many images were replaced.
    """
    parts = self.image_parts()
    sizes = [self.image_size(i, j) for i, j in parts]
    keep = min(KEEP_IMAGES, len(parts))
    while keep and sum(sizes[len(sizes) - keep:]) > IMAGE_HISTORY_CHARS:
      keep -= 1
    old = parts[: len(parts) - keep]
    first = self.swap_images(old, lambda path: IMAGE_REMOVED.format(path=path))
    if first is not None:
      self.strip_thinking(first)
    return len(old)

  def disable_images(self) -> int | None:
    """Turns images off: text replaces those in the history, no view_image.

    Returns:
      The index of the first message changed, or None if there was none.
    """
    self.no_images = True
    self.tools = [
        t for t in self.tools if t["function"]["name"] != "view_image"
    ]
    first = self.swap_images(self.image_parts(), lambda path: IMAGE_REFUSED)
    if first is not None:
      self.strip_thinking(first)
    return first

  async def reject_images(self, error: str) -> bool:
    """Takes the images out when an endpoint refused a request holding them.

    A last resort for a bad request that no other rule explained, and only
    while the conversation holds an image: it removes them all, so a second
    refusal is not blamed on images again.

    Args:
      error: The error message of the refused request.

    Returns:
      True if there were images, so the next request differs.
    """
    if not self.image_parts():
      return False
    self.disable_images()
    shown = re.sub(r"[A-Za-z0-9+/=]{200,}", "...", error)[:200]
    await self.session.log(
        f"request with images refused ({shown}); sent again without them, and"
        " view_image is off"
    )
    return True

  def unread(self) -> list[dict[str, Any]]:
    """Returns tool result messages appended after the last assistant turn.

    Returns:
      List of unread `"tool"` role message dictionaries.
    """
    last = max(
        (n for n, m in enumerate(self.messages) if m["role"] == "assistant"),
        default=0,
    )
    return [m for m in self.messages[last:] if m["role"] == "tool"]

  async def compact(self, force: bool = False) -> bool:
    """Compacts conversation history without modifying unread tool results.

    First truncates older read tool outputs (keeping `KEEP_RECENT_RESULTS`
    unless `force` is `True`). If that is insufficient, summarizes older turns
    via a model call. Claude binds each thinking block to the turns before it,
    so the blocks after the first edit are dropped (earlier ones stay).

    Args:
      force: Whether compaction was triggered by a context-full error.

    Returns:
      `True` if any tool results were truncated or turns were summarized.
    """
    unread = {id(m) for m in self.unread()}
    # old images go first, so the notes call below does not carry them
    images = self.drop_old_images()
    if images:
      await self.session.log(f"context: removed {images} old images")
    results = [
        (n, m) for n, m in enumerate(self.messages) if m["role"] == "tool"
    ]
    # with `force`, the endpoint's own count of the prompt wins when it is
    # larger: the estimate can run low
    cuts, size = [], max(
        self.estimate_prompt_tokens(), self.prompt_tokens if force else 0
    )
    for n, m in results if force else results[:-KEEP_RECENT_RESULTS]:
      if force and self.context_window and size <= self.compact_at():
        break
      if len(m["content"]) > 600 and id(m) not in unread:
        size -= (len(m["content"]) - 400) // 4
        m["content"] = (
            m["content"][:400]
            + "\n[... removed to save context; run the tool again if needed"
            " ...]"
        )
        cuts.append(n)
    if cuts or images:
      if cuts:
        await self.session.log(f"context: cut {len(cuts)} old tool results")
        # the blocks after the first edited result were bound to its old text
        self.strip_thinking(cuts[0])
      self.prompt_tokens = self.estimate_prompt_tokens()
      if (
          not force
          or not self.context_window
          or self.prompt_tokens <= self.compact_at()
      ):
        return True
    cut = len(self.messages) - 6
    # the kept turns must not start with tool results whose call was replaced by
    # the notes
    while cut > 3 and self.messages[cut]["role"] == "tool":
      cut -= 1
    if cut < 10:  # too few turns to be worth a notes call
      return bool(cuts or images)
    try:
      notes = await self.stream(
          self.messages[:cut] + [{"role": "user", "content": SUMMARY_PROMPT}],
          "none",
          self.finish_margin,
      )
    except (openai.APIError, StreamCut, asyncio.TimeoutError) as exc:
      await self.session.log(
          f"context: notes failed ({str(exc)[:200] or 'out of time'})"
      )
      return bool(cuts or images)
    await self.report(notes)
    if notes.finish is None:
      await self.session.log(
          "context: the notes were cut short, so the turns are kept"
      )
      return bool(cuts or images)
    text = visible(notes.text)
    if not text:
      await self.session.log(
          "context: the notes came back empty, so the turns are kept"
      )
      return bool(cuts or images)
    if notes.finish == "length":
      text += "\n[the notes were cut off at the output limit]"
    self.messages = (
        self.messages[:2]
        + [{
            "role": "user",
            "content": (
                "Your notes on the work so far (earlier "
                "turns were removed to save context):\n"
                + text
            ),
        }]
        + self.messages[cut:]
    )
    # the kept turns' blocks were bound to the turns the notes replaced
    self.strip_thinking()
    await self.session.log(f"context: replaced {cut - 2} messages with notes")
    self.prompt_tokens = self.estimate_prompt_tokens()
    return True

  def cut_unread(self) -> bool:
    """Truncates unread tool results as a last resort when context is full.

    Clips each unread tool output exceeding `2 * UNREAD_KEEP` to an equal share
    of the remaining context window (or halves it when the window size is
    unknown).

    Returns:
      `True` if at least one unread tool result was shortened, else `False`.
    """
    unread = [m for m in self.unread() if len(m["content"]) > 2 * UNREAD_KEEP]
    if not unread:
      return False
    share = None
    if self.context_window:
      rest = (
          self.estimate_prompt_tokens()
          - sum(len(m["content"]) for m in unread) // 4
      )
      share = (self.compact_at() - rest) * 4 // len(unread)
    for m in unread:
      size = len(m["content"])
      # a share within 100 characters of the size would barely shrink it
      keep = size // 2 if share is None or share >= size - 100 else share
      m["content"] = clip(m["content"], max(UNREAD_KEEP, keep))
    self.prompt_tokens = self.estimate_prompt_tokens()
    return True


async def solve(session: taskbridge.Session) -> str:
  """Runs `Agent` on `session` and returns the final answer.

  Args:
    session: Active task session.

  Returns:
    The final summary string returned by the agent.
  """
  print(
      f"task: workdir {session.workdir}, model {MODEL},"
      f" {len(session.mcp_servers)} MCP server(s)",
      file=sys.stderr,
  )
  return await Agent(session).run()


if __name__ == "__main__":
  taskbridge.run(solve)
