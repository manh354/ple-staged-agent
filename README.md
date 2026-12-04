# ple-staged-agent

An agent harness for [Physical-Engineering's Last Exam](https://ple-bench.com),
submitted to the [Kaggle harness competition](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The harness is a WebSocket server (serve.py) that drives one Google-sponsored
model through a PLE task. It runs four stages in four separate conversations:

| Stage | Conversation | Tools | Purpose |
|---|---|---|---|
| RECON | none | none | fixed shell probe: file inventory, installed libraries, binaries, MCP servers, and the deliverable paths parsed out of the instruction |
| PLAN | planner | bash, read_file | read the project, write a per-deliverable plan with method, code clauses, and a check |
| BUILD | builder | bash, read, write, edit, append, MCP | produce each deliverable at its exact path and format, earliest valid version first |
| VERIFY / REPAIR | verifier, then builder | bash, read_file | reopen every deliverable, recompute the headline numbers, feed numbered gaps back to the builder |

A deterministic gate then checks that every deliverable path exists and is not
empty before the summary is sent. A missing or wrong-format deliverable scores
zero for that task, so the gate does not rely on the model's opinion of its own
work.

## Layout

| File | Purpose |
|---|---|
| serve.py | stage sequence, prompts, deliverable parsing, deterministic gate |
| harness.py | engine: model client, retries, context recovery, tools, MCP bridge, token accounting |
| taskbridge.py | the competition serve protocol (WebSocket, per-task session, cancellation) |
| submission.yaml | model, install, and serve commands |
| requirements.txt | pinned dependencies |
| artifacts/ | dev-set outputs and manifest.json written by eval/run.py |

## Parameters

| Variable | Default | Meaning |
|---|---|---|
| REASONING_EFFORT | model default (max for Claude, high otherwise) | reasoning level per call |
| MAX_OUTPUT_TOKENS | 32000 | output cap per call |
| PLE_ROUNDS | 2 | verify-and-repair rounds |
| PLE_NO_PLAN | unset | 1 skips the planner (ablation) |
| PLE_NO_VERIFY | unset | 1 skips verify and repair (ablation) |
| PLE_NO_PROBE | unset | 1 skips the environment probe (ablation) |

## Reproducing the dev score

The kit needs a Linux Docker daemon, uv, and Harbor:

    uv tool install harbor==0.20.0 --with websockets
    uv run python -m kit check ../ple-staged-agent
    uv run python eval/run.py ../ple-staged-agent --env-file local.env

local.env holds MODEL_PROXY_URL and MODEL_PROXY_KEY (or a personal model's key)
and stays outside this repository.

## License

Apache 2.0. See LICENSE.
