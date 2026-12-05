# Copyright 2026 The PLE Harness Authors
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
"""A staged engineering harness: recon, plan, build, verify, repair.

The pipeline is deterministic where it can be, so model turns are spent on
engineering judgement rather than on discovery:

1. RECON runs a fixed shell probe (files, formats, installed libraries, MCP
   servers) and parses the deliverable paths out of the instruction. No model
   call is needed, so the first prompt already contains the environment.
2. PLAN reads the project and writes an engineering plan with one line per
   deliverable: path, format, required content, method, and check.
3. BUILD executes it. It must leave a valid file at every deliverable path
   early, then keep improving it, so a timeout still scores above zero.
4. VERIFY opens each deliverable in a fresh conversation and lists gaps.
5. REPAIR feeds the gaps back to the builder, then a deterministic gate checks
   every deliverable path exists and is non-empty before the summary is sent.

Every stage is a separate conversation, so reasoning never accumulates in one
context window. PLE_NO_PLAN, PLE_NO_VERIFY, PLE_ROUNDS and PLE_NO_PROBE ablate
the stages for controlled experiments.
"""

import json
import os
import re

import harness
import taskbridge

PLANNER = """You are a senior engineer planning work for another engineer who will carry it out in a Linux container \
with no internet access. The engineer has bash, read_file, write_file, edit_file and append_file, plus any task MCP \
servers. bash starts in {workdir}.

The task, the deliverable paths already extracted from it, and a probe of the environment are below. Read the source \
files you need with your tools, but do not create or change any file.

Reply with a plan, not prose: for each deliverable, its exact path and format, what it must contain (every section, \
table, column or field the task names), which source files supply each number, the engineering method and code \
clauses to apply, and the check that proves it is right. Then list the units, code references, and constants that are \
easy to get wrong here. Order the work so the highest-scoring deliverable is finished first.

End the plan with a section headed REQUIREMENTS listing R1, R2, ... one line each, for every distinct thing the task \
asks the engineer to state, decide, compute, produce, record in an application, or send: one requirement per line, \
phrased as a checkable claim ("states that ...", "records ... in ...", "the file is named ..."). Include the wording \
the task fixes (names, addressees, dates, sheet names, column headers, layer names). These lines are the scoring \
checklist later stages audit, so do not merge two requirements into one line and do not leave any out."""

BUILDER = """You are an expert engineer completing a task in a Linux container with no internet access. Your tools act \
inside it, and bash starts in {workdir}. A plan is provided; follow it, and correct it where the files show it is \
wrong.

Rules that decide your score:
- Write each deliverable to the EXACT path and format the task requires. A deliverable at the wrong path or in the \
wrong format scores zero for that item.
- Create a valid first version of every deliverable early, then improve it. Never leave a deliverable missing while \
you perfect another.
- Compute with code, not by hand. Run the calculation in bash and print intermediate values.
- When the task serves applications over MCP (documents, spreadsheets, email, CAD), the actions taken inside those \
applications are graded: record the documents, send the emails, open the work packages the task asks for.
- Reopen every deliverable with the right library to confirm it parses and holds the values you wrote.
- If the deliverable is a program, run it end to end into a scratch output path, then open what it produced with the \
right library. The task grades the artefact your program builds, not the code.
- The container holds only the libraries the probe listed. Where one the task names is missing, parse the format with \
the standard library rather than assuming an importer exists.
- If a deliverable is an archive, build it from a staging folder with the exact internal layout the task names \
(root-level names, sheet names, column headers, layer names), then list its contents to confirm.
- These tasks are scored against many independent constraint families, not one mark: breadth beats depth. Get every \
family present (each sheet, column, drawing layer, register row, scenario) before perfecting any single one, because \
credit is roughly the fraction of families the deliverable satisfies.
- Keep the exact file name the task fixes. A document saved under a different name reads as missing.
- Work through the plan's REQUIREMENTS list explicitly. Each one must be answered in the deliverable where the task \
asks for it, in the task's own words and fixed names, not implied. A requirement you satisfy but never state earns \
little or nothing when the deliverable is read against a checklist.

When the work is complete, reply without calling a tool: a short summary of each deliverable, its path, the key \
results a reviewer should check, and one line per requirement saying where it is answered."""

VERIFIER = """You are a reviewing engineer auditing another engineer's deliverables in a Linux container. You get the \
task, the deliverables extracted from it, the plan, and the engineer's summary. bash starts in {workdir}.

Open every deliverable with your tools and check it against the task itself:
- Does the file exist at the exact path, in the exact format, and does it open with the right library?
- Does it contain every section, table, column, field, or drawing the task asks for?
- Recompute at least the headline numbers independently from the source files.
- For application tasks, check that the records the task asks for were actually created in the application.
- If the deliverable is a document, render or extract its text (soffice, pdftotext, python-docx, openpyxl) and read \
what a reviewer would see. A value that exists in the file but reads as a different number, a truncated table, or a \
missing addressee is a gap.
- Go through the plan's REQUIREMENTS list one line at a time and decide, for each, whether the deliverable states it \
in the task's own terms.

Do not create or change any file. Reply with the single word PASS if everything holds. Otherwise reply with a \
numbered list of concrete gaps, each naming the file, the missing or wrong content, and the fix. Name every \
unanswered requirement by its R number."""

# Files whose existence and shape the deterministic gate checks.
DELIVERABLE = re.compile(
    r"(?<![\w./-])/[A-Za-z0-9_][A-Za-z0-9_./-]{2,200}"
    r"\.(?:zip|xlsx|docx|pptx|pdf|ifc|dxf|csv|json|md|txt|py|html|xml|ya?ml)\b"
)

# Deliverable files the instruction only names (no absolute path). Task text often
# fixes the exact file name a document must be saved under, and a document under a
# different name reads as missing.
NAMED_FILE = re.compile(
    r"(?<![\w./-])([A-Za-z0-9][A-Za-z0-9_.-]{0,80}"
    r"\.(?:zip|xlsx|docx|pptx|pdf|ifc|dxf|csv|json|md|txt|py|html|xml|ya?ml))\b"
)
# A literal the instruction fixes: sheet names, column headers, layer names and
# file names all appear backticked in these tasks.
LITERAL = re.compile(r"`([^`\n]{1,80})`")
# A literal that names a file rather than a schema entry: every deliverable and
# input file in these tasks has an extension, and a column header never does.
PATHLIKE = re.compile(r"\.(?:zip|xlsx|docx|pptx|pdf|ifc|dxf|csv|json|md|txt|py|html|xml|ya?ml|png|jpg|toml)$", re.I)

# A deliverable given relative to the workdir, such as output/solution.py.
RELATIVE = re.compile(
    r"(?<![\w./-])([A-Za-z0-9_][A-Za-z0-9_./-]{2,120}"
    r"\.(?:zip|xlsx|docx|pptx|pdf|ifc|dxf|csv|json|md|txt|py|html|xml|ya?ml))\b"
)

# A deliverable given relative to the workdir, such as output/solution.py.
RELATIVE = re.compile(
    r"(?<![\w./-])([A-Za-z0-9_][A-Za-z0-9_./-]{2,120}"
    r"\.(?:zip|xlsx|docx|pptx|pdf|ifc|dxf|csv|json|md|txt|py|html|xml|ya?ml))\b"
)

# Roots searched when a deliverable is named without a path.
SEARCH_ROOTS = ("/filesystem", "/app/output", "/app/files", "/app/tools/.apps_data", ".")

# Environment probe: no model call, so the first prompt already knows the box.
PROBE = r"""
cd {workdir} 2>/dev/null || cd /
echo "== pwd =="; pwd
echo "== top level =="; ls -la
echo "== files by extension (maxdepth 4) =="
find . -maxdepth 4 -type f 2>/dev/null | sed 's/.*\.//' | sort | uniq -c | sort -rn | head -15
echo "== file inventory (maxdepth 3) =="
find . -maxdepth 3 -type f -printf '%10s %p\n' 2>/dev/null | sort -k2 | head -120
echo "== total files =="; find . -type f 2>/dev/null | wc -l
echo "== python =="; python3 -V 2>&1
python3 - <<'PY' 2>&1
import importlib.util
mods = ["openpyxl","pandas","numpy","scipy","docx","pptx","fitz","pypdf","PyPDF2","pdfplumber",
        "ifcopenshell","ezdxf","reportlab","xlsxwriter","shapely","matplotlib","PIL","sympy",
        "dateutil","bs4","lxml","striprtf","cadquery","trimesh","pint","CoolProp"]
ok = [m for m in mods if importlib.util.find_spec(m)]
print("available:", " ".join(ok))
print("missing:  ", " ".join(m for m in mods if m not in ok))
PY
python3 - <<'PY' 2>&1
import pkgutil
mods = sorted({m.name for m in pkgutil.iter_modules() if not m.name.startswith("_")})
print("importable modules:", len(mods))
print(" ".join(mods[:160]))
PY
echo "== binaries =="
for b in soffice libreoffice pdftotext pdfinfo qpdf convert mutool 7z zip unzip jq sqlite3 node pip pip3 gs pandoc; do
  command -v 2>/dev/null >/dev/null && true; command -v "$b" >/dev/null 2>&1 && printf '%s ' "$b"
done; echo
echo "== task readme =="
for f in task.md README.md brief.md; do
  [ -f "$f" ] && echo "found $f ($(wc -c < "$f") bytes)"
done
echo "== task dirs =="
for d in /app /app/files /app/output /filesystem /filesystem/output /app/tools /app/tools/.apps_data /mnt/data /data; do
  if [ -d "$d" ]; then echo "$d: $(ls -A "$d" 2>/dev/null | head -5 | tr '\n' ' ')"; fi
done
"""


def parse_deliverables(instruction):
  """Extracts likely deliverable paths from the task instruction.

  Args:
    instruction: The verbatim task text.

  Returns:
    A sorted list of unique absolute paths named in the instruction.
  """
  found = []
  for match in DELIVERABLE.finditer(instruction):
    path = match.group(0).rstrip(".,;:)")
    if path not in found:
      found.append(path)
  return found


async def recon(engine, session):
  """Probes the task container and returns a compact environment digest.

  Args:
    engine: The task engine.
    session: Active taskbridge.Session.

  Returns:
    The probe output, clipped to keep the first prompt small.
  """
  if os.environ.get("PLE_NO_PROBE") == "1":
    return "(probe disabled)"
  # Not str.format: the probe contains Python set comprehensions, and a brace in
  # it must stay a brace.
  result = await session.exec(
      PROBE.replace("{workdir}", session.workdir), timeout_sec=180
  )
  digest = result.get("output") or ""
  await session.log(f"recon: {len(digest)} bytes of environment output")
  return harness.clip(digest)


def parse_contract(instruction, deliverables, names):
  """Collects the literal names the instruction fixes, per deliverable.

  The tasks state their interface in backticks: the file to write, the sheets
  inside it, the column headers each sheet carries, the DXF layers. Handing that
  list back verbatim costs a few hundred tokens and removes the most common way
  a good answer scores nothing - a schema name that is nearly right.

  Args:
    instruction: The verbatim task text.
    deliverables: Absolute deliverable paths.
    names: Deliverable file names without a path.

  Returns:
    The identifier-like literals the task states, in the order they appear.
  """
  seen = []
  for match in LITERAL.finditer(instruction):
    token = match.group(1).strip()
    if not token or len(token) > 40 or token in seen:
      continue
    if any(c in token for c in " \t/\\"):
      continue
    if PATHLIKE.search(token) or len(token) < 2:
      continue
    if token.strip("-_.0123456789") == "" or token.startswith('"'):
      continue
    seen.append(token)
    if len(seen) >= 120:
      break
  return seen


def parse_named_files(instruction, deliverables):
  """Extracts deliverable file names that the instruction does not path-qualify.

  Args:
    instruction: The verbatim task text.
    deliverables: Absolute paths already parsed from it.

  Returns:
    A list of bare file names, excluding any whose basename is already one of
    the absolute deliverables.
  """
  known = {p.rsplit("/", 1)[-1] for p in deliverables}
  found = []
  for match in NAMED_FILE.finditer(instruction):
    name = match.group(1).strip().rstrip(".,")
    if "/" in name or name in known or name in found:
      continue
    # A name that is only a heading word such as "task.md" is still worth one
    # existence check: it costs a single find.
    found.append(name)
  # Paths written relative to the workdir, such as output/solution.py.
  for match in RELATIVE.finditer(instruction):
    rel = match.group(1).strip().rstrip(".,")
    if rel.startswith("/") or rel in known or rel in found:
      continue
    if rel.rsplit("/", 1)[-1] in known:
      continue
    found.append(rel)
  return found


async def gate(session, deliverables, names):
  """Checks each deliverable exists and is not empty.

  Args:
    session: Active taskbridge.Session.
    deliverables: Paths parsed from the instruction.

  Returns:
    A list of (path, problem) pairs; empty when every path is present.
  """
  problems, found = [], 0
  # Paths relative to the workdir and absolute paths are both tested directly;
  # a bare name is searched for under the roots a deliverable can land in.
  direct = [path for path in deliverables if path.startswith("/")]
  direct += [path for path in names if "/" in path]
  if direct:
    quoted = " ".join("'" + path + "'" for path in direct)
    script = (
        'for f in ' + quoted + '; do '
        'case "$f" in /*) p="$f";; *) p="' + session.workdir + '/$f";; esac; '
        'if [ ! -e "$p" ]; then echo "MISSING $f"; '
        'elif [ ! -s "$p" ]; then echo "EMPTY $f"; '
        'else echo "OK $f"; fi; done'
    )
    result = await session.exec(script, timeout_sec=60)
    for line in (result.get("output") or "").splitlines():
      parts = line.split(" ", 2)
      if parts and parts[0] in ("MISSING", "EMPTY"):
        kind = parts[0].lower()
        if not parts[-1].startswith("/"):
          kind += " (relative)"
        problems.append((parts[-1], kind))
      elif parts and parts[0] == "OK":
        found += 1
  names = [name for name in names if "/" not in name]
  if names:
    # A named deliverable may live anywhere the task pointed at, so search the
    # roots a deliverable can plausibly be written under.
    quoted = " ".join("'" + name + "'" for name in names)
    script = (
        'for n in ' + quoted + '; do'
        ' hit=$(find ' + " ".join(SEARCH_ROOTS) + ' -type f -name "$n" 2>/dev/null'
        ' | head -1);'
        ' if [ -z "$hit" ]; then echo "MISSING $n";'
        ' elif [ ! -s "$hit" ]; then echo "EMPTY $n ($hit)";'
        ' else echo "OK $n at $hit"; fi; done'
    )
    result = await session.exec(script, timeout_sec=90)
    for line in (result.get("output") or "").splitlines():
      if line.startswith("MISSING "):
        problems.append((line[8:], "missing by name"))
      elif line.startswith("EMPTY "):
        problems.append((line[6:], "empty by name"))
      elif line.startswith("OK "):
        found += 1
  return problems, found


async def safe_step(engine, messages, tools, until, final=False, max_calls=0):
  """Runs one model step, surviving a model error instead of ending the task.

  A provider can reject a request for reasons the harness cannot fix (an
  unsupported parameter, a context window that cannot be trimmed far enough, a
  model that refuses). Losing the stage is recoverable; losing the task is not,
  because the deliverables on disk and the final summary are what get graded.

  Args:
    engine: The task engine.
    messages: The stage's conversation.
    tools: Tool definitions for the stage.
    until: Remaining task seconds at which the stage wraps up.
    final: Whether to keep session.final_message updated.
    max_calls: Model calls this stage may spend, 0 for no stage cap.

  Returns:
    The stage's answer, or an empty string when the stage failed.
  """
  engine.start_stage()
  try:
    return await engine.step(messages, tools, until, final, max_calls)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    await engine.session.log(
        f"stage failed and was skipped: {type(exc).__name__}: {str(exc)[:300]}"
    )
    return ""


async def stamps(session, deliverables, names):
  """Records size and mtime of deliverables that already exist before the run.

  Some tasks ship a stub at the deliverable path that raises SystemExit. A file
  that still carries its initial stamp at the end was never authored, so it must
  not read as delivered.

  Args:
    session: Active taskbridge.Session.
    deliverables: Absolute deliverable paths.
    names: Deliverable paths and names from the instruction.

  Returns:
    A dict of workdir-relative path to its "size mtime" stamp.
  """
  direct = [path for path in deliverables if path.startswith("/")]
  direct += [path for path in names if "/" in path]
  direct += ["/" + name for name in names if "/" not in name]
  if not direct:
    return {}
  quoted = " ".join("'" + path + "'" for path in direct)
  script = (
      'for f in ' + quoted + '; do '
      'case "$f" in /*) p="$f";; *) p="' + session.workdir + '/$f";; esac; '
      'if [ -e "$p" ]; then echo "$f $(stat -c "%s %Y" "$p")"; fi; done'
  )
  try:
    result = await session.exec(script, timeout_sec=60)
  except Exception:  # pylint: disable=broad-exception-caught
    return {}
  found = {}
  for line in (result.get("output") or "").splitlines():
    parts = line.split(" ")
    if len(parts) == 3:
      found[parts[0]] = parts[1] + " " + parts[2]
  return found


async def inventory(session, deliverables, names):
  """Lists the deliverables on disk with their sizes, for the final message.

  Args:
    session: Active taskbridge.Session.
    deliverables: Absolute deliverable paths.
    names: Deliverable file names the task fixes.

  Returns:
    One line per deliverable found, or an empty string.
  """
  parts = []
  direct = [path for path in deliverables if path.startswith("/")]
  direct += [path for path in names if "/" in path]
  if direct:
    parts.append(
        'for f in ' + " ".join("'" + path + "'" for path in direct) + '; do '
        'case "$f" in /*) p="$f";; *) p="' + session.workdir + '/$f";; esac; '
        '[ -s "$p" ] && echo "$(stat -c %s "$p") bytes  $p"; done'
    )
  for name in [n for n in names if "/" not in n]:
    parts.append(
        'find ' + " ".join(SEARCH_ROOTS) + ' -type f -name "' + name + '" -size +0'
        ' 2>/dev/null | head -1 | while read -r hit; do echo "$(stat -c %s "$hit")'
        ' bytes  $hit"; done'
    )
  if not parts:
    return ""
  try:
    result = await session.exec("; ".join(parts), timeout_sec=90)
  except Exception:  # pylint: disable=broad-exception-caught
    return ""
  lines = [line.strip() for line in (result.get("output") or "").splitlines() if line.strip()]
  return "\n".join("- " + line for line in lines[:40])


async def solve(session):
  """Runs the recon, plan, build, verify, repair pipeline for one task.

  Args:
    session: Active taskbridge.Session for the task.

  Returns:
    The final summary sent as final_message.
  """
  engine = harness.Engine(session)
  total = session.time_left()

  def until(share):
    """Converts a remaining-time share into a wrap-up threshold.

    Args:
      share: Fraction of the task's total time that should remain when the step
        wraps up.

    Returns:
      The remaining-seconds threshold, or 0 when the task is untimed.
    """
    return 0 if total is None else total * share

  def room(wrap_up, need=120):
    """Checks whether a step still has time to be worth starting.

    Args:
      wrap_up: The step's wrap-up threshold in remaining seconds.
      need: Seconds the step needs to be worth starting.

    Returns:
      True when at least need seconds remain before wrap_up.
    """
    left = session.time_left()
    return left is None or left - wrap_up >= need

  # One stage must not consume the task's whole call budget: planning that eats
  # it leaves nothing to write the deliverable with.
  cap = int(os.environ.get("PLE_MAX_CALLS", "0"))
  plan_cap = max(6, int(cap * 0.18)) if cap else 0
  check_cap = max(4, int(cap * 0.12)) if cap else 0

  instruction = session.instruction
  deliverables = parse_deliverables(instruction)
  names = parse_named_files(instruction, deliverables)
  contract = parse_contract(instruction, deliverables, names)
  await session.log(
      "deliverables: " + json.dumps(deliverables) + " named: " + json.dumps(names)
      + " literals: " + str(len(contract))
  )
  await engine.connect_mcp()
  digest = await recon(engine, session)
  initial = await stamps(session, deliverables, names)

  named = "\n".join("- " + p for p in deliverables) or (
      "- no path is named literally; infer each one from the task"
  )
  servers = json.dumps([
      {"name": s["name"], "tools": len(s["tools"])} for s in engine.mcp
  ])
  brief = (
      "# Task\n" + instruction
      + "\n\n# Deliverable paths extracted from the task\n" + named
      + "\n\n# Deliverable file names the task fixes\n"
      + ("\n".join("- " + n for n in names) or "- none")
      + "\n\n# Literal names the task fixes (sheet names, column headers, layers,"
      " file names - use them exactly, in this order)\n"
      + (", ".join(contract) or "- none in backticks; read the task for the exact names")
      + "\n\n# Environment probe (bash starts in " + session.workdir + ")\n"
      + digest
      + "\n\n# Task MCP servers\n" + servers + "\n"
  )

  # ---- PLAN -------------------------------------------------------------
  plan = ""
  if os.environ.get("PLE_NO_PLAN") != "1":
    plan = await safe_step(
        engine,
        harness.conversation(PLANNER, session, brief),
        engine.tools(read_only=True),
        until(0.88),
        max_calls=plan_cap,
    )
  await session.log("plan (" + str(len(plan)) + " chars): " + plan[:700])

  # ---- BUILD -----------------------------------------------------------
  verifying = os.environ.get("PLE_NO_VERIFY") != "1"
  work = harness.conversation(
      BUILDER,
      session,
      brief + ("\n\n# Plan from the planning engineer\n" + plan if plan else ""),
  )
  summary = await safe_step(
      engine, work, engine.tools(), until(0.22 if verifying else 0.03), final=True
  )

  # ---- VERIFY AND REPAIR -----------------------------------------------
  rounds = int(os.environ.get("PLE_ROUNDS", "2")) if verifying else 0
  for _ in range(rounds):
    if not room(until(0.10)):
      break
    review = (
        "# Task\n" + instruction + "\n\n# Deliverable paths\n"
        + "".join("- " + p + "\n" for p in deliverables)
        + "\n# The plan\n" + plan
        + "\n\n# The engineer's summary\n" + summary
    )
    verdict = await safe_step(
        engine,
        harness.conversation(VERIFIER, session, review),
        engine.tools(read_only=True),
        until(0.10),
        max_calls=check_cap,
    )
    await session.log("verifier: " + verdict[:900])
    if verdict.strip("*_. \r\n\t").upper() in ("", "PASS"):
      break
    if not room(harness.WRAP_UP_SEC):
      break
    work.append({
        "role": "user",
        "content": (
            "A reviewing engineer checked your deliverables against the task"
            " and found these gaps:\n" + verdict + "\n\nFix them, then reply"
            " with your updated summary."
        ),
    })
    summary = await safe_step(
        engine, work, engine.tools(), until(0.06), final=True
    ) or summary

  # ---- DETERMINISTIC GATE ----------------------------------------------
  after = await stamps(session, deliverables, names)
  missing, found = await gate(session, deliverables, names)
  untouched = [path for path, stamp in initial.items() if after.get(path) == stamp]
  if untouched:
    # The path exists, but it is the file the task shipped there. A stub that
    # still raises SystemExit scores zero, so treat it as not delivered.
    await session.log("gate: untouched from the start: " + ", ".join(untouched))
    missing += [(path, "still the file the task shipped") for path in untouched if path not in [m[0] for m in missing]]
    found = max(0, found - len(untouched))
  if missing:
    await session.log(
        "gate: " + str(found) + " present; " + "; ".join(
            path + " " + problem for path, problem in missing
        )
    )
  # A path the instruction merely mentions in passing must not trigger a repair
  # round when the real deliverable was produced; a relative path is gated only
  # when nothing at all turned up.
  critical = [m for m in missing if not m[1].endswith("(relative)")]
  if not critical and not found:
    critical = missing
  if critical and room(harness.WRAP_UP_SEC, 60):
    note = "\n".join("- " + path + " is " + problem for path, problem in critical)
    work.append({
        "role": "user",
        "content": (
            "The required deliverables are not all on disk:\n" + note
            + "\n\nCreate or repair each one now at the exact path in the"
            " format the task asks for, then reply with your summary."
        ),
    })
    summary = await safe_step(
        engine, work, engine.tools(), harness.WRAP_UP_SEC, final=True
    ) or summary

  # ---- FINAL MESSAGE ----------------------------------------------------
  # The judge reads final_message alongside the files, and a model that ends on
  # a bare verdict ("PASS") leaves it useless. Keep a substantial answer and
  # append a deterministic inventory of what is actually on disk.
  listing = await inventory(session, deliverables, names)
  text = (summary or session.final_message or "").strip()
  if len(text) < 200 or text.strip("*_. ").upper() in ("PASS", "DONE", "OK"):
    text = "Deliverables produced for this task:"
  final = text + "\n\n## Files delivered\n" + (listing or "- none found")
  if missing:
    final += "\n\n## Not produced\n" + "\n".join(
        "- " + path + " (" + problem + ")" for path, problem in missing
    )

  await session.log(
      "done: calls=" + str(engine.calls) + " tools=" + str(engine.tool_calls)
      + " in=" + str(engine.input_tokens) + " out=" + str(engine.output_tokens)
  )
  return final


if __name__ == "__main__":
  taskbridge.run(solve)
