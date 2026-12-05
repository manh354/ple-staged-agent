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
"""Agent engine: model calls, tool dispatch, MCP bridging, and role loops.

The engine owns everything that is not specific to a phase of the work: the
OpenAI-compatible client, retries and context-overflow recovery, the task
container tools, the task's MCP servers, token accounting, and the deadline
arithmetic. serve.py sequences the phases (scout, plan, build, verify, fix) on
top of it.
"""

import asyncio
import json
import os
import re

import openai
import taskbridge

MODEL = os.environ.get("MODEL_NAME", "")
# The gateway defaults sponsored models to their highest reasoning level. That is
# the right default for engineering deliverables; REASONING_EFFORT lowers it for
# cost experiments.
MAX_EFFORT = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT) else "high"
)
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
# Claude caches a prompt prefix only at an explicit cache breakpoint.
CACHE_MARK = "claude" in MODEL.lower()
RESULT_CHARS = int(os.environ.get("RESULT_CHARS", "20000"))
CUT_KEEP = 1000
MAX_NUDGES = 3
WRAP_UP_SEC = 240
RETRY_WAITS = (5, 15, 30, 60, 120)
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WRAP_UP = {
    "role": "user",
    "content": "Time is almost up. Stop and reply with your summary.",
}
# Compute ceiling for the whole task, in model calls and in tokens (input plus
# output). 0 disables a ceiling. These are the knobs behind the score-versus-cost
# curve: lower them and the agent wraps up earlier.
# 200 calls is roughly the ceiling a 6-hour task can spend productively; it also
# stops a model that loops on the same failing tool call from burning the whole
# budget, since the agent then wraps up and sends what it has.
MAX_CALLS = int(os.environ.get("PLE_MAX_CALLS", "200"))
# Minimum seconds between model calls. A free tier is request-per-minute limited,
# and a paced run finishes the task instead of spending its budget on 429s.
MIN_CALL_GAP = float(os.environ.get("PLE_MIN_CALL_GAP", "0"))
MAX_TOKENS = int(os.environ.get("PLE_MAX_TOKENS", "0"))
BUDGET_UP = {
    "role": "user",
    "content": (
        "The compute budget for this task is spent. Stop investigating, finish"
        " the deliverable you are working on with what you have, and reply with"
        " your summary."
    ),
}
# Tool names must satisfy ^[a-zA-Z0-9_-]{1,64}$ for OpenAI-style endpoints.
NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")
# Above this many MCP tools the catalog is exposed through one generic tool plus
# a JSON file the model can grep, instead of one tool per MCP tool.
MCP_DIRECT_MAX = 40


def tool(name, description, **params):
  """Builds an OpenAI function-tool definition.

  Args:
    name: Function name matching ^[a-zA-Z0-9_-]{1,64}$.
    description: Human-readable description of what the tool does.
    **params: Parameter names mapped to a JSON Schema type string.

  Returns:
    An OpenAI tool specification dictionary.
  """
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": {k: {"type": v} for k, v in params.items()},
              "required": list(params),
          },
      },
  }


BASH = tool(
    "bash",
    "Run a bash command in the task container (120 s limit). Returns the exit"
    " code and the combined stdout and stderr. Each call is a fresh shell: cd"
    " and exported variables do not persist, files do.",
    command="string",
)
READ = tool(
    "read_file",
    "Read a text file from the task container, starting at byte offset (default"
    " 0). Returns up to 200 KB.",
    path="string",
    offset="integer",
)
WRITE = tool(
    "write_file",
    "Create or overwrite a file in the task container; parent folders are"
    " created. Use for new deliverables and full rewrites.",
    path="string",
    content="string",
)
EDIT = tool(
    "edit_file",
    "Replace one exact substring in a text file. Cheaper than rewriting a whole"
    " file; the old text must appear exactly once.",
    path="string",
    old="string",
    new="string",
)
APPEND = tool(
    "append_file",
    "Append text to a file, creating it if missing.",
    path="string",
    content="string",
)

BASE_TOOLS = [BASH, READ, WRITE, EDIT, APPEND]
READ_ONLY = [BASH, READ]


def clip(text):
  """Middle-truncates long tool output, keeping its head and tail.

  Args:
    text: Tool output string.

  Returns:
    The string, or a middle-truncated version of it.
  """
  if len(text) <= RESULT_CHARS:
    return text
  half = RESULT_CHARS // 2
  cut = len(text) - RESULT_CHARS
  return f"{text[:half]}\n[... {cut} characters cut ...]\n{text[-half:]}"


def marked(messages):
  """Returns the message list a Claude call sends, with cache breakpoints.

  Args:
    messages: The conversation in OpenAI chat format.

  Returns:
    The conversation, marked for prompt caching when the model is Claude.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


def conversation(system, session, prompt):
  """Creates the initial [system, user] message list for a role.

  Args:
    system: System prompt template containing {workdir}.
    session: Active taskbridge.Session for the task.
    prompt: Initial user message.

  Returns:
    A two-element message list.
  """
  return [
      {"role": "system", "content": system.format(workdir=session.workdir)},
      {"role": "user", "content": prompt},
  ]


class Engine:
  """Per-task agent engine: model client, tools, MCP servers, deadline."""

  def __init__(self, session):
    """Initializes the engine for one task session.

    Args:
      session: Active taskbridge.Session for the task.
    """
    self.session = session
    self.client = openai.AsyncOpenAI(max_retries=5, timeout=1800)
    self.mcp = []  # [{"name","url","client","tools"}]
    self.mcp_names = {}  # exposed tool name -> (server name, mcp tool name)
    self.mcp_generic = False
    self.calls = 0
    self.tool_calls = 0
    # Consecutive tool calls this role is not allowed to make. A model that keeps
    # asking for a tool it does not have would otherwise spend the whole budget.
    self.refused = 0
    # Calls spent in the current stage, so one stage cannot eat the whole task
    # budget before the stage that writes the deliverable runs.
    self.stage_calls = 0
    self.last_call = 0.0
    self.input_tokens = 0
    self.output_tokens = 0

  # ---------------------------------------------------------------- MCP ----
  async def connect_mcp(self):
    """Connects to the task's MCP servers and records their tool catalogs.

    Failures are logged and skipped: a task whose MCP server is unreachable can
    still be attempted with the container tools.
    """
    servers = list(getattr(self.session, "mcp_servers", []) or [])
    if not servers:
      return
    total = 0
    for server in servers:
      name = str(server.get("name") or "mcp")
      url = str(server.get("url") or "")
      if not url:
        continue
      client = taskbridge.MCPClient(self.session, url, client="ple-harness")
      try:
        await client.initialize()
        tools = await client.list_tools()
      except Exception as exc:  # pylint: disable=broad-exception-caught
        await self.session.log(
            f"mcp {name}: unavailable ({type(exc).__name__}: {str(exc)[:160]})"
        )
        continue
      self.mcp.append(
          {"name": name, "url": url, "client": client, "tools": tools}
      )
      total += len(tools)
      await self.session.log(f"mcp {name}: {len(tools)} tools")
    if not self.mcp:
      return
    self.mcp_generic = total > MCP_DIRECT_MAX
    if self.mcp_generic:
      # Keep the catalog out of the prompt: the model greps it with bash.
      catalog = [
          {
              "server": s["name"],
              "tool": t["name"],
              "description": t.get("description", ""),
              "input": t.get("inputSchema", {}),
          }
          for s in self.mcp
          for t in s["tools"]
      ]
      await self.session.write_file(
          "/tmp/mcp_catalog.json", json.dumps(catalog, indent=1).encode()
      )
      await self.session.log(
          f"mcp: {total} tools written to /tmp/mcp_catalog.json (generic tool)"
      )
      return
    for server in self.mcp:
      for spec in server["tools"]:
        exposed = NAME_OK.sub("_", f"mcp_{server['name']}_{spec['name']}")[:64]
        self.mcp_names[exposed] = (server["name"], spec["name"])

  def tools(self, read_only=False):
    """Returns the tool list for a role.

    Args:
      read_only: Whether the role may only inspect, never write or act.

    Returns:
      A list of OpenAI tool definitions.
    """
    if read_only:
      return list(READ_ONLY)
    specs = list(BASE_TOOLS)
    if self.mcp_generic:
      specs.append(
          tool(
              "mcp_tools",
              "Search the task's MCP tool catalog by substring; returns the"
              " matching server, tool, description and input schema. An empty"
              " query lists the tool count per server.",
              query="string",
          )
      )
      specs.append(
          tool(
              "mcp_call",
              "Call one tool on one of the task's MCP servers (documents,"
              " spreadsheets, email, CAD). arguments is a JSON object matching"
              " that tool's input schema.",
              server="string",
              tool="string",
              arguments="string",
          )
      )
      return specs
    for exposed, (server_name, tool_name) in self.mcp_names.items():
      found = next(
          (
              spec
              for server in self.mcp
              if server["name"] == server_name
              for spec in server["tools"]
              if spec["name"] == tool_name
          ),
          None,
      )
      if not found:
        continue
      specs.append({
          "type": "function",
          "function": {
              "name": exposed,
              "description": f"[{server_name}] {found.get('description', '')[:1400]}",
              "parameters": found.get("inputSchema")
              or {"type": "object", "properties": {}},
          },
      })
    return specs

  async def _mcp_call(self, server_name, tool_name, arguments):
    """Calls one MCP tool and flattens its result to text.

    Args:
      server_name: Name of the task MCP server.
      tool_name: Tool to call on that server.
      arguments: Argument dictionary for the tool.

    Returns:
      The tool's text output, or an error string.
    """
    server = next((s for s in self.mcp if s["name"] == server_name), None)
    if server is None:
      return (
          f"error: no MCP server named {server_name}; servers are"
          f" {[s['name'] for s in self.mcp]}"
      )
    try:
      result = await server["client"].call_tool(tool_name, arguments)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return f"error: {tool_name} failed: {type(exc).__name__}: {str(exc)[:400]}"
    parts = []
    for item in result.get("content") or []:
      if isinstance(item, dict) and item.get("type") == "text":
        parts.append(str(item.get("text", "")))
      elif isinstance(item, dict):
        parts.append(f"[{item.get('type')}]")
    text = "\n".join(parts) or json.dumps(result)[:4000]
    if result.get("isError"):
      text = f"error from {tool_name}: {text}"
    return clip(text)

  # --------------------------------------------------------------- tools ----
  async def run_tool(self, fn, allowed=None):
    """Executes one tool call and returns its output text.

    Args:
      fn: The function-call dictionary from the model (name and arguments).
      allowed: Names this role may call. A call outside the list is refused with
        an error string instead of being executed, so a read-only role such as
        the verifier cannot change a deliverable by mistake.

    Returns:
      Output text for the model. Failures come back as strings starting with
      "error:", never as exceptions, so a bad call cannot end the task.
    """
    name = fn["name"]
    if allowed is not None and name not in allowed:
      self.refused += 1
      return (
          f"error: the tool {name} is not available to you in this step; you may"
          f" use {sorted(allowed)}"
      )
    try:
      args = json.loads(fn["arguments"] or "{}")
      if not isinstance(args, dict):
        raise TypeError("not a JSON object")
      fn["arguments"] = json.dumps(args, allow_nan=False)
    except (TypeError, ValueError) as exc:
      fn["arguments"] = "{}"
      return (
          f"error: the arguments are not a JSON object ({exc}); send the call"
          " again"
      )
    self.tool_calls += 1
    try:
      if name == "bash":
        result = await self.session.exec(args["command"])
        return clip(f"exit code {result['exit_code']}\n{result['output']}")
      if name == "read_file":
        limit = int(args.get("offset") or 0)
        data = await self.session.read_file(args["path"])
        text = data[limit:limit + 200_000].decode("utf-8", "replace")
        if limit:
          text = f"[from byte {limit} of {len(data)}]\n{text}"
        return clip(text)
      if name == "write_file":
        size = await self.session.write_file(args["path"], args["content"])
        return f"wrote {size} bytes to {args['path']}"
      if name == "append_file":
        size = await self.session.write_file(
            args["path"], args["content"], append=True
        )
        return f"appended {size} bytes to {args['path']}"
      if name == "edit_file":
        data = (await self.session.read_file(args["path"])).decode(
            "utf-8", "replace"
        )
        old, new = args["old"], args["new"]
        count = data.count(old)
        if count != 1:
          return (
              f"error: the old text appears {count} times in {args['path']};"
              " make it unique or write the whole file"
          )
        await self.session.write_file(
            args["path"], data.replace(old, new, 1).encode()
        )
        return f"replaced 1 occurrence in {args['path']}"
      if name == "mcp_tools":
        query = (args.get("query") or "").lower()
        if not query:
          return json.dumps({s["name"]: len(s["tools"]) for s in self.mcp})
        rows = []
        for server in self.mcp:
          for spec in server["tools"]:
            row = {
                "server": server["name"],
                "tool": spec["name"],
                "description": spec.get("description", ""),
                "input": spec.get("inputSchema", {}),
            }
            if query in json.dumps(row).lower():
              rows.append(row)
        return clip(json.dumps(rows[:12], indent=1))
      if name == "mcp_call":
        return await self._mcp_call(
            args["server"],
            args["tool"],
            json.loads(args.get("arguments") or "{}"),
        )
      if name in self.mcp_names:
        server_name, tool_name = self.mcp_names[name]
        return await self._mcp_call(server_name, tool_name, args)
      return f"error: there is no tool named {name}"
    except (taskbridge.TaskError, KeyError, ValueError, TypeError) as exc:
      return f"error: {type(exc).__name__}: {str(exc)[:400]}"

  # ----------------------------------------------------------- the loop ----
  async def shorten(self, messages):
    """Truncates the older half of long tool results to free context.

    Args:
      messages: The conversation, modified in place.

    Returns:
      Whether anything was truncated.
    """
    long = [
        n
        for n, m in enumerate(messages)
        if m.get("role") == "tool"
        and isinstance(m.get("content"), str)
        and len(m["content"]) > 2 * CUT_KEEP
    ]
    if long:
      cut = long[: max(1, len(long) // 2)]
      for n in cut:
        messages[n]["content"] = (
            messages[n]["content"][:CUT_KEEP]
            + "\n[... cut to save context; run the tool again if needed]"
        )
      await self.session.log(f"context full: cut {len(cut)} old tool results")
      return True
    # Nothing left to trim: drop the middle of the conversation but keep the
    # system prompt, the task, and the most recent turns, so the run continues
    # from the state on disk instead of failing outright.
    if len(messages) > 10:
      keep = messages[:2] + [{
          "role": "user",
          "content": (
              "[Earlier turns were dropped because the context was full."
              " Continue from the files on disk: list the deliverables, check"
              " them, and finish.]"
          ),
      }] + messages[-6:]
      dropped = len(messages) - 8
      messages[:] = keep
      await self.session.log(f"context full: dropped {dropped} middle turns")
      return True
    return False

  async def recover(self, messages, exc, waits, until):
    """Decides whether to retry a failed model call.

    Args:
      messages: The conversation, shortened when the context is full.
      exc: The openai.APIError raised by the call.
      waits: Iterator over the remaining backoff intervals.
      until: Task seconds that must remain before the step wraps up.

    Returns:
      True to retry the call, False to re-raise.
    """
    status = getattr(exc, "status_code", None)
    if status == 400 and CONTEXT_FULL.search(str(exc)):
      return await self.shorten(messages)
    wait = next(waits, None)
    if wait is None or not (
        status is None or status in (408, 409, 429) or status >= 500
    ):
      return False
    left = self.session.time_left()
    if left is not None and left > until:
      wait = min(wait, left - until)
    await self.session.log(
        f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s"
    )
    await asyncio.sleep(wait)
    return True

  def start_stage(self):
    """Resets the per-stage call counter before a stage begins."""
    self.stage_calls = 0

  async def step(self, messages, tools, until, final=False, max_calls=0):
    """Runs one role's tool-calling loop until the model answers without a call.

    Args:
      messages: Mutable conversation history.
      tools: Tool definitions this role may use.
      until: Remaining task seconds at which this step wraps up.
      final: Whether to keep session.final_message updated.

    Returns:
      The role's final text answer.
    """
    nudges, head, waits = 0, "", iter(RETRY_WAITS)
    while True:
      left = self.session.time_left()
      spent = (
          (MAX_CALLS and self.calls >= MAX_CALLS)
          or (MAX_TOKENS and self.input_tokens + self.output_tokens >= MAX_TOKENS)
          or (max_calls and self.stage_calls >= max_calls)
      )
      wrap_up = (left is not None and left < until) or bool(spent)
      if wrap_up and messages[-1:] != [BUDGET_UP if spent else WRAP_UP]:
        messages.append(dict(BUDGET_UP if spent else WRAP_UP))
      if left is None:
        timeout = None
      elif wrap_up:
        timeout = min(WRAP_UP_SEC, left)
      else:
        timeout = left - until
      try:
        if MIN_CALL_GAP:
          # Pace the calls: a free tier answers 429 long before it runs out of
          # work, and a paced run finishes instead of retrying.
          gap = self.last_call + MIN_CALL_GAP - asyncio.get_running_loop().time()
          if gap > 0:
            await asyncio.sleep(gap)
        self.last_call = asyncio.get_running_loop().time()
        self.calls += 1
        self.stage_calls += 1
        reply = await asyncio.wait_for(
            self.client.chat.completions.create(
                model=MODEL,
                messages=marked(messages),
                tools=tools,
                tool_choice="none" if wrap_up else "auto",
                reasoning_effort=EFFORT,
                max_completion_tokens=MAX_OUTPUT_TOKENS,
            ),
            timeout,
        )
      except asyncio.TimeoutError:
        if wrap_up:
          return head
        continue
      except openai.APIError as exc:
        if await self.recover(messages, exc, waits, until):
          continue
        raise
      waits = iter(RETRY_WAITS)
      if reply.usage:
        details = getattr(reply.usage, "prompt_tokens_details", None)
        self.input_tokens += reply.usage.prompt_tokens or 0
        self.output_tokens += reply.usage.completion_tokens or 0
        await self.session.usage(
            MODEL,
            reply.usage.prompt_tokens or 0,
            reply.usage.completion_tokens or 0,
            getattr(details, "cached_tokens", 0) or 0,
        )
      message = reply.choices[0].message
      cut = reply.choices[0].finish_reason == "length"
      text = head + (message.content or "")
      if final and text:
        self.session.final_message = text
      # Sent back as returned: Gemini refuses a tool call that comes back
      # without its thought signature.
      turn = message.model_dump(exclude_none=True)
      if wrap_up or not message.tool_calls:
        turn.pop("tool_calls", None)
        if message.content:
          messages.append(turn)
        if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
          return text
        nudges, head = nudges + 1, text
        messages.append({
            "role": "user",
            "content": (
                "Your reply was cut off; continue where it stopped."
                if cut
                else "Continue, and finish with your answer."
            ),
        })
        continue
      nudges, head = 0, ""
      messages.append(turn)
      allowed = {spec["function"]["name"] for spec in tools}
      before = self.refused
      for call in turn["tool_calls"]:
        await self.session.log(
            f"{call['function']['name']} {call['function']['arguments'][:160]}"
        )
        content = await self.run_tool(call["function"], allowed)
        messages.append(
            {"role": "tool", "tool_call_id": call["id"], "content": content}
        )
      if self.refused > before:
        # Three turns in a row of nothing but refusals means this role cannot do
        # what it is trying to do; end the step instead of spending the budget.
        refusals = getattr(self, "refusal_turns", 0) + 1
        self.refusal_turns = refusals
        if refusals >= 3:
          await self.session.log("step stopped: the model keeps asking for tools it does not have")
          return head
      else:
        self.refusal_turns = 0
      if left is not None:
        messages[-1]["content"] += (
            f"\n[{int((self.session.time_left() - until) // 60)} minutes left"
            " for this step]"
        )
