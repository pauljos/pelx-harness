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

"""Deterministic deliverable-verification gate for the Pi harness.

The competition's score is a lexicographic objective: a hard gate `G` first, then
a quality term. From the published writeup, `s = 0.4*p + 0.6*G*O'` (hard
families add a 4th-power discount on `O'`), so `G=0` caps every task at `0.4*p`
and a task whose deliverable is never written scores `0`. Two failure classes
dominate the dev set:

  * "stopped without saving" — the run ends with no deliverable file at all
    (`files: {}` in the manifest), scoring exactly `0`; and
  * "wrote it to the wrong place / wrong format" — `G=0` despite work being done.

This module extracts the deliverable manifest from the task instruction and runs
a deterministic feasibility check against the task container's filesystem. It is
deliberately *conservative*: it only ever flags a file that is missing, empty,
or structurally invalid, never a content judgment, so a fix round can only add
value and cannot overwrite a passing deliverable with a worse one.
"""

from __future__ import annotations

import ast
import base64
import dataclasses
import io
import re
import shlex
import zipfile

import taskbridge

# Kinds of deliverable. `single_file` covers docx/xlsx/eml/pdf and any other
# named file whose exact path the instruction states.
SUBMISSION_ZIP = "submission_zip"
SOLUTION_PY = "solution_py"
IFC = "ifc"
OUTPUT_DIR = "output_dir"
SINGLE_FILE = "single_file"

# Priority-ordered deliverable-signalling phrases. Each maps to a regex whose
# single capture group is the deliverable path (or filename). Input files are
# mentioned all over these instructions (`docs/example.ifc`, screening-memo
# v1.docx, ...), so extraction is keyed on the *phrasing that names the
# deliverable*, never on a bare filename mention.
_DELIVERABLE_RULES: list[tuple[str, str]] = [
    # "write your deliverable to `/filesystem/.../output/submission.zip`"
    (SUBMISSION_ZIP, r"write (?:the final deliverable|your deliverable) to `([^`\n]+)`"),
    # "Save the files that make up your answer under `output/`"
    (OUTPUT_DIR, r"Save the files that make up your answer under `([^`\n]+)`"),
    # "One self-contained Python script at output/solution.py" (backticks optional)
    (SOLUTION_PY, r"One self-contained Python script at\s+`?([^\s`\n]+solution\.py)`?"),
    # "Save it as", "Save the memo as", "saved as", "save the finished record as"
    # ... X.docx/xlsx/eml/pdf (backticks optional).
    (SINGLE_FILE, r"\b(?:Save|saved)\b(?: it)?(?: the (?:finished )?(?:Word )?(?:memo|letter|note|response|reply|record|file))? as `?([^\s`\n]+\.(?:docx|xlsx|eml|pdf))`?"),
    # "Return your work as a single Word document named X.docx"
    (SINGLE_FILE, r"single Word document named `?([A-Za-z0-9_\- ]+\.docx)`?"),
    # "Submit `submission/model.ifc`"
    (IFC, r"Submit `([^`\n]+\.ifc)`"),
    # "Produce `output/submission.zip` ..." / "Hand back `output/submission.zip`"
    (SUBMISSION_ZIP, r"(?:Produce|Hand back) `([^`\n]*submission\.zip)`"),
]

# Canonical deliverable paths safe to match wherever they appear in backticks
# (they never name an input file).
_CANONICAL_PATHS = [
    (SUBMISSION_ZIP, re.compile(r"`([^`\n]*submission\.zip)`")),
    (SOLUTION_PY, re.compile(r"`([^`\n]*solution\.py)`")),
    (IFC, re.compile(r"`((?:\./)?submission/model\.ifc)`")),
]


@dataclasses.dataclass
class Deliverable:
  """One required deliverable named by the instruction.

  Attributes:
    kind: One of the `*` kind constants.
    path: The path exactly as the instruction writes it (absolute, relative to
      `workdir`, or a bare filename).
  """

  kind: str
  path: str


@dataclasses.dataclass
class GateReport:
  """The outcome of the deterministic feasibility gate.

  Attributes:
    passed: Whether every required deliverable exists, is non-empty, and passes
      the structural check for its format.
    problems: Concrete, file-specific failures (empty when `passed`).
    checked: Human-readable summary of what was verified, for the run log.
  """

  passed: bool
  problems: list[str]
  checked: list[str]


def extract_deliverables(instruction: str) -> list[Deliverable]:
  """Extracts the deliverable manifest from a task instruction.

  Args:
    instruction: The verbatim task instruction (`session.instruction`).

  Returns:
    The list of required deliverables in the order the instruction names them,
    with duplicates removed. Empty when no recognised deliverable phrasing is
    present (the gate then declines to hold the task, avoiding false positives).
  """
  found: list[Deliverable] = []

  for kind, pattern in _DELIVERABLE_RULES:
    for match in re.finditer(pattern, instruction, re.I):
      path = match.group(1).strip()
      if path:
        found.append(Deliverable(kind, path))

  # Canonical deliverable paths appear in contexts the rules above may miss
  # (e.g. "Write **`output/submission.zip`** containing ...").
  for kind, compiled in _CANONICAL_PATHS:
    for match in compiled.finditer(instruction):
      found.append(Deliverable(kind, match.group(1).strip()))

  # Collapse same-kind deliverables that name the same file (same basename),
  # preferring an absolute `/filesystem/...` path over a relative or bare
  # duplicate. Blind tasks name the deliverable both as the absolute
  # `/filesystem/.../output/submission.zip` (real location) and as the relative
  # `output/submission.zip` (in a "Produce ..." line), which must not be checked
  # as a second, distinct file.
  by_key: dict[tuple[str, str], Deliverable] = {}
  order: list[tuple[str, str]] = []
  for d in found:
    base = d.path.rstrip("/").rsplit("/", 1)[-1]
    key = (d.kind, base)
    existing = by_key.get(key)
    if existing is None:
      by_key[key] = d
      order.append(key)
    elif d.path.startswith("/") and not existing.path.startswith("/"):
      by_key[key] = d
  return [by_key[k] for k in order]


def _candidates(d: Deliverable, workdir: str) -> list[str]:
  """Lists the container paths where `d.path` might actually live.

  The evaluator resolves relative paths against `workdir`; absolute `/filesystem`
  paths also have a nested `/filesystem/filesystem/...` twin that several
  graders accept (see `eval/dev_set.yaml`). Checking all candidates lets the
  gate distinguish "missing" from "misplaced".

  Args:
    d: The deliverable.
    workdir: The task's working directory.

  Returns:
    Candidate absolute paths, most likely first, without duplicates.
  """
  p = d.path
  cands: list[str] = [p]
  if p.startswith("/filesystem/"):
    cands.append("/filesystem/filesystem/" + p[len("/filesystem/"):])
  elif not p.startswith("/"):
    cands.append(f"{workdir.rstrip('/')}/{p}")
    if "/" not in p:
      # document-store tasks grade everything under /filesystem/
      cands.append(f"/filesystem/{p}")
  seen: list[str] = []
  for c in cands:
    if c not in seen:
      seen.append(c)
  return seen


def _check_format(kind: str, path: str, data: bytes) -> str | None:
  """Returns a failure string if `data` is structurally invalid, else `None`.

  Only unambiguous, format-level defects are reported: a zip that will not open,
  a Python file that will not parse, an IFC without a STEP header, an Office
  file that is not a zip container. Content correctness is deliberately out of
  scope so the gate cannot false-positive a passing deliverable.

  Args:
    kind: The deliverable kind.
    path: The deliverable path (used in the failure message).
    data: The file's bytes.

  Returns:
    A failure description, or `None` when the file is structurally sound.
  """
  if kind == SUBMISSION_ZIP or path.lower().endswith(".zip"):
    if not zipfile.is_zipfile(io.BytesIO(data)):
      return f"{path} is not a valid zip archive"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
      if not zf.namelist():
        return f"{path} is an empty zip archive"
    return None
  if kind == SOLUTION_PY or path.lower().endswith(".py"):
    if not data.strip():
      return f"{path} is empty"
    try:
      ast.parse(data.decode("utf-8", "replace"))
    except SyntaxError as exc:
      return f"{path} does not parse: {exc}"
    return None
  if kind == IFC or path.lower().endswith(".ifc"):
    head = data[:512].decode("utf-8", "replace")
    if "ISO-10303-21" not in head:
      return f"{path} is not an IFC STEP file (no ISO-10303-21 header)"
    return None
  low = path.lower()
  if low.endswith((".docx", ".xlsx", ".pptx")):
    if not zipfile.is_zipfile(io.BytesIO(data)):
      return f"{path} is not a valid Office (zip) file"
    return None
  if low.endswith(".pdf"):
    if not data.startswith(b"%PDF"):
      return f"{path} is not a valid PDF (no %PDF header)"
    return None
  # .eml and anything else: existence + non-empty is the only safe check.
  return None


async def run_gate(session: taskbridge.Session, deliverables: list[Deliverable]) -> GateReport:
  """Runs the deterministic feasibility gate against the task container.

  Args:
    session: The active task session.
    deliverables: The manifest from `extract_deliverables`.

  Returns:
    A `GateReport`. When no deliverables were extracted, the report passes with
    an explanatory note rather than holding the task.
  """
  if not deliverables:
    return GateReport(
        True,
        [],
        ["no recognised deliverable phrasing; gate declined to hold the task"],
    )

  problems: list[str] = []
  checked: list[str] = []
  for d in deliverables:
    if d.kind == OUTPUT_DIR:
      report = await _check_dir(session, d.path)
    elif d.kind == SINGLE_FILE and not d.path.startswith("/"):
      # Rubric tasks grade broad directories; a named file may legitimately live
      # anywhere under one of them, so search by basename rather than exact path.
      report = await _check_by_basename(session, d)
    else:
      # Exact-path deliverable: probe each candidate path.
      report = await _check_file(session, d, _candidates(d, session.workdir))
    problems.extend(report["problems"])
    checked.extend(report["checked"])

  return GateReport(not problems, problems, checked)


async def _check_by_basename(
    session: taskbridge.Session, d: Deliverable
) -> dict[str, list[str]]:
  """Finds a named file by basename under the grader-read directories.

  Used for rubric tasks whose instruction names the file (e.g.
  "named Municipal_Witness_Test_Package.docx") but leaves its directory to the
  agent; the grader reads `/filesystem/`, `/app/output/`, and
  `/app/tools/.apps_data/`, so a file anywhere under those roots satisfies the
  deliverable.

  Args:
    session: The active task session.
    d: The deliverable (a bare or relative filename).

  Returns:
    `{"problems": [...], "checked": [...]}`.
  """
  base = d.path.rsplit("/", 1)[-1]
  q = shlex.quote(base)
  roots = ["/filesystem", "/app/output", "/app/tools/.apps_data"]
  for root in roots:
    rq = shlex.quote(root)
    command = (
        f'test -d {rq} && find {rq} -type f -iname {q} -print -quit 2>/dev/null'
        " | grep -q . && echo FOUND"
    )
    try:
      result = await session.exec(command, timeout_sec=60)
    except taskbridge.TaskError:
      continue
    if "FOUND" in result.get("output", ""):
      return {
          "problems": [],
          "checked": [f"{base}: found under {root}"],
      }
  return {"problems": [f"{d.path}: file not found under the graded directories"], "checked": []}


async def _check_dir(session: taskbridge.Session, path: str) -> dict[str, list[str]]:
  """Checks that a directory deliverable exists and holds at least one file."""
  candidates = _candidates(Deliverable(OUTPUT_DIR, path), session.workdir)
  for candidate in candidates:
    q = shlex.quote(candidate)
    command = (
        f'test -d {q} && find {q} -type f -print -quit 2>/dev/null | grep -q .'
        " && echo FOUND"
    )
    try:
      result = await session.exec(command, timeout_sec=60)
    except taskbridge.TaskError:
      continue
    if "FOUND" in result.get("output", ""):
      return {
          "problems": [],
          "checked": [f"{candidate}: directory holds at least one file"],
      }
  return {"problems": [f"{path}: directory is missing or empty"], "checked": []}


async def _check_file(
    session: taskbridge.Session, d: Deliverable, candidates: list[str]
) -> dict[str, list[str]]:
  """Checks a file deliverable across its candidate paths.

  A candidate is accepted when it exists and is non-empty; the first accepted
  candidate is then format-checked. A candidate that exists but is empty is
  reported rather than skipped (an empty `submission.zip` still scores `0`).

  Args:
    session: The active task session.
    d: The deliverable.
    candidates: Candidate container paths, most likely first.

  Returns:
    `{"problems": [...], "checked": [...]}`.
  """
  empty_path = None
  for path in candidates:
    result = await session.read_result(path)
    if not result.get("ok"):
      continue
    if result.get("size", 0) == 0:
      empty_path = empty_path or path
      continue
    if result.get("truncated"):
      # Larger than the 10 MB single-read cap; existence + size is enough.
      return {
          "problems": [],
          "checked": [f"{path}: exists ({result.get('size')} bytes, > 10 MB)"],
      }
    data = base64.b64decode(result.get("content_b64") or b"")
    failure = _check_format(d.kind, path, data)
    if failure:
      return {"problems": [failure], "checked": [f"{path}: found but invalid"]}
    return {"problems": [], "checked": [f"{path}: exists and is valid"]}

  if empty_path is not None:
    return {
        "problems": [f"{d.path}: file is empty (expected a non-empty {d.kind})"],
        "checked": [],
    }
  return {
      "problems": [
          f"{d.path}: file not found on disk (looked at {', '.join(candidates)})"
      ],
      "checked": [],
  }


def format_problems(problems: list[str]) -> str:
  """Formats gate problems as a numbered list for the agent's fix prompt."""
  if not problems:
    return ""
  lines = ["The required deliverables failed a check on disk:"]
  lines.extend(f"{i}. {p}" for i, p in enumerate(problems, 1))
  return "\n".join(lines)
