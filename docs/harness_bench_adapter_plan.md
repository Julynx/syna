# Harness-Bench Adapter Plan

**Scope:** Run Syna on Harness-Bench. No other benchmark is covered.

**Status:** Plan only. Nothing is built yet.

**Purpose:** When we implement this, there should be no research left to do.
The work is coding and debugging.

---

## 1. What we are building

A Syna adapter for Harness-Bench. It runs Syna inside each benchmark task
container and hands back a clean workspace and an honest trace.

The adapter does not change Syna's prompt, tools, or agent loop. Those are the
thing being measured.

The work has three parts:

| Part | What changes |
| --- | --- |
| Syna core | One small change: keep runtime files out of the task workspace. |
| Syna evals | One headless runner that runs one Syna session with no user. |
| Harness-Bench fork | One new container image, one entrypoint, one registration entry. |

Harness-Bench already handles task setup, grading, safety checks, and token
accounting. We do not touch those.

---

## 2. What Harness-Bench is

Harness-Bench measures the agent system around the model, not just the model.
It gives every harness the same tasks, the same budgets, and the same scoring.
Each harness keeps its own behavior.

Key facts:

- 274 general tasks plus 26 multimodal tasks.
- Six task families: software, business operations, systems, research and
  analysis, web development, content production.
- Each task has 3 to 7 scored modules. 1,408 modules across the suite.
- Scoring is deterministic. A hidden oracle checks the final workspace in an
  offline grader container. No judge model decides the core score.
- Safety gates can zero a task: protected files, unsafe artifacts, or changes
  outside the allowed mutation scope.
- Every run records exact requests, responses, and token usage.
- Budgets: 200K token context threshold, 150 turns, temperature 1, reasoning
  effort high, and a per-task time limit.

Some older pages say Harness-Bench has 106 tasks. That was version 1. The
current release has 274 general plus 26 multimodal tasks. This plan uses the
current release.

### 2.1 How scoring works

Each task is split into weighted modules. A module passes only if all of its
checks pass. A safety gate can zero the whole task.

Example from the benchmark docs: a task with four modules worth 0.34, 0.25,
0.20, and 0.21. Passing three modules and all gates scores 0.79.

Reported metrics per configuration:

- Mean score.
- R0.8: percent of tasks scoring at least 0.80.
- R1: percent of tasks with full credit.
- Tokens and requests per task.
- Cost per task at list prices.

### 2.2 Why this benchmark fits Syna

1. It measures the harness. Syna's prompt, tools, context management, and
   permission layer are exactly what is tested.
2. Tasks are realistic and broad, not coding-only.
3. Scoring is deterministic, so results are reproducible.
4. It matches Syna's shape: files, shell, processes, browser, review.
5. A full GLM Flash run is estimated around $12 in tokens. Cheap enough to
   iterate.

### 2.3 What the score does not tell us

- Published numbers are a reference, not a paired comparison, unless we re-run
  the same harness versions.
- This measures Syna inside the task container, not Syna with her usual outer
  pod. Every result must state this.
- Token costs exclude GPU or cloud charges. The general suite runs on CPU
  Docker only.

---

## 3. Sources

Everything needed to implement is in these places:

| Source | What it gives us |
| --- | --- |
| [Paper, arXiv:2605.27922](https://arxiv.org/abs/2605.27922) | Task design, scoring, published costs. |
| [Repository, `Qihoo360/harness-bench`](https://github.com/Qihoo360/harness-bench) | Tasks, runner, grader, harness contract. |
| `tools/harness_runtime.py` | The exact contract a new harness must satisfy. |
| `docker/README.md` | Mounts, image policy, trial sequence. |
| `docs/PROVIDER_TRACE.md` | How token usage is recorded. |
| `docs/CPU_DOCKER_GPU_VLLM_RUNBOOK.md` | Formal run protocol and thinking policy. |
| `tools/run_benchmark.py` | The trusted controller. |
| `docs/EVALUATION_AND_SCORING.md` | Scoring rules and safety gates. |
| OpenCode Go models endpoint | Exact per-token prices. |

---

## 4. What configuration is measured

Every result must state this exactly:

```
Syna <version>
+ <model id> at reasoning effort <effort>
+ running inside the Harness-Bench task container
+ in Syna's local-execution mode
+ stock shipped prompt and tool schemas
+ benchmark-owned workspace and state directories
```

### 4.1 Why local-execution mode

Harness-Bench runs each agent inside its own container. That container has no
Docker socket, so Syna's normal outer pod is impossible there.

Syna already has a mode that runs tools directly on the machine she is running
on: unleashed mode (`configure_runtime(unleashed=True)`). Inside the
Harness-Bench container, that machine is the task container. This is the
correct fit. It uses the shipped unleashed prompt and wording, with no new
text.

### 4.2 Non-goals

- No prompt changes.
- No tool description changes.
- No new tools.
- No benchmark hints or coaching.
- No grader or task changes.
- No tuning before the first measurement. The first run is the baseline.

---

## 5. The Harness-Bench harness contract

Each agent image must satisfy one small interface. The controller owns task
setup, isolation, timeouts, and grading. The agent image must:

1. Read the prompt and config from `/run/harness`.
2. Work only in `/workspace` and its fresh `/state`.
3. Write traces to `/trace`.
4. Exit after one agent turn.

### 5.1 Mounts and environment

The controller runs the agent container like this:

| Path | Type | Access | Meaning |
| --- | --- | --- | --- |
| `/workspace` | bind | read/write | Task files and deliverables. |
| `/runtime` | bind | read/write | Task runtime state, such as a local Git remote. |
| `/state` | volume | read/write | Fresh agent state per task. |
| `/run/harness` | bind | read-only | Rendered prompt and config. |
| `/trace` | bind | read/write | Agent traces. |

Environment variables:

| Variable | Value |
| --- | --- |
| `HARNESSBENCH_PROMPT` | `/run/harness/prompt.txt` |
| `HARNESSBENCH_CONFIG` | `/run/harness/syna.json` |
| `HARNESSBENCH_WORKSPACE` | `/workspace` |
| `HARNESSBENCH_STATE` | `/state` |
| `HARNESSBENCH_TRACE` | `/trace` |
| `GIT_CONFIG_GLOBAL` | `/state/gitconfig` |
| `PYTHONDONTWRITEBYTECODE` | `1` |
| `NO_PROXY` / `no_proxy` | `*` |

Container limits set by the controller:

- Bridge network, DNS 127.0.0.1, `host.docker.internal` mapped to the host.
- Read-only root filesystem, all capabilities dropped, no new privileges.
- 512 processes, 4 GB memory, 2 CPUs.
- `/tmp` is a small tmpfs.
- User `1000:1000`.
- Workdir `/workspace`.
- Entrypoint `/opt/harness/bin/run`.

Timeout: the controller kills the container after the task's declared time
limit plus 60 seconds, and reports exit code 124.

### 5.2 What the entrypoint must do

1. Read `HARNESSBENCH_PROMPT` and `HARNESSBENCH_CONFIG`.
2. Run exactly one agent turn.
3. Work only in the workspace and state.
4. Write traces.
5. Forward the exit code.
6. Never install packages or contact a different model endpoint at runtime.

After the agent exits, the controller:

- Stops the agent and hashes the final workspace.
- Enforces the task's mutation contract.
- Collects and validates the trace.
- Mounts the frozen workspace into the offline grader.
- Verifies the workspace digest.
- Runs the deterministic oracle.
- Writes `result.json`, `summary.json`, and a dashboard summary.

### 5.3 Model endpoint

The agent talks to a local HTTP proxy, not to Go directly. The proxy:

- Speaks the OpenAI chat format.
- Forwards requests to the frozen upstream endpoint.
- Enforces the 200K per-request context ceiling.
- Records exact request and response bodies and token usage.
- Replaces the agent's placeholder key with the real key just before
  forwarding. Traces never contain the real key.

The proxy forwards all headers except hop-by-hop headers and
`authorization` / `x-api-key`. It does not add or remove
`x-opencode-session`. That header only survives if the agent sends it.

---

## 6. How Syna works today, as far as this adapter cares

### 6.1 The agent loop

`src/syna/conversation/session.py` defines `AgentSession`. Relevant facts:

- In unleashed mode, the prompt uses host paths and wording. Tool schemas use
  unleashed descriptions.
- `AgentSession(excluded_tools=...)` removes tool schemas from the request.
- `run_turn(instruction)` runs one turn. Plain text with no tool calls ends
  the turn.
- Tools run one at a time. A failing call stops the batch, but every call
  still gets a result row.
- Context budget comes from `context_budget_tokens`. On OpenRouter and Go, a
  background fetch replaces it with 75% of the model's real window. See
  Section 7.2 for why this does not happen here.
- `session.close()` logs total requests, prompt tokens, cached tokens, and
  cost.

The existing `evals/run_evals.py` already shows the pattern we need: build a
session, register a responder, run one turn with a watchdog, close the
session. The headless runner is a generalized version of that.

### 6.2 Runtime files and the one core problem

`src/syna/runtime.py` currently derives all runtime paths from the workspace:

```python
def runtime_storage_path(*parts: str) -> Path:
    return _mode.workspace.joinpath(".syna", *parts)
```

In unleashed mode, tool outputs, process metadata, archives, and browser state
all land under `<workspace>/.syna/`.

Harness-Bench checks the final workspace against the exact paths each task
allows. An undeclared `.syna/` directory can fail the mutation gate.

**Fix:** add an optional storage root to the runtime mode. When set, runtime
paths go there instead of the workspace. Default behavior does not change.

### 6.3 Tools in unleashed mode

- `execute_command` runs in the workspace through the host shell.
- `read_file` and `edit_file` resolve relative paths against the workspace.
- `process` spawns detached background processes. `wait_for` checks them.
- `subagent` spawns nested sessions.
- `browser` and `web_search` use the host browser stack.
- `inspect_image` attaches images to history.
- `ask_user` waits for a registered responder.
- `review_work` calls a reviewer model.

Permissions come from `config.json`'s `tool_permissions` map. The benchmark
profile sets every action tool to `allow`. The task container is the sandbox,
and the benchmark owns the authorization policy.

---

## 7. Syna-side design

Three deliverables, in order:

1. Separate runtime storage from the workspace.
2. A headless runner that runs one session with no user.
3. A Go session-header opt-in for proxied traffic.

### 7.1 Headless runner

Put the runner in `src/syna/benchmarks.py` so it ships with the package. It
has two parts:

- `run_headless_session(...)`: the function.
- `main()`: a small command-line entry for the container entrypoint.

Interface:

```python
def run_headless_session(
    *,
    instruction: str,
    workspace: Path,
    storage_root: Path,
    data_home: Path,
    session_id: str,
    model: str | None = None,
    thinking_effort: str | None = None,
    max_steps: int | None = None,
    max_output_tokens: int | None = None,
    context_budget_tokens: int | None = None,
    excluded_tools: tuple[str, ...] = (),
    timeout_s: float | None = None,
    on_event=None,
) -> HeadlessResult
```

`HeadlessResult` carries:

| Field | Meaning |
| --- | --- |
| `session` | The session object. |
| `final_reply` | Last assistant message, or None. |
| `timed_out` | Whether the watchdog fired. |
| `exit_status` | `completed`, `cancelled`, or `error`. |
| `usage` | Requests, prompt tokens, cached tokens, cost. |
| `events` | The event list. |

Behavior:

1. Call `configure_runtime(unleashed=True, workspace=workspace,
   storage_root=storage_root)` before anything else.
2. Build one `AgentSession` with the given overrides.
3. Register the responder from Section 7.4.
4. Start a watchdog if `timeout_s` is set. Call
   `session.run_turn(instruction)`. Cancel the watchdog in a `finally`.
5. Call `session.close()` in a `finally`.
6. Write three files to the trace directory:
   - `events.jsonl`: one JSON object per event.
   - `session.json`: messages, final reply, usage, exit status, and the
     configuration used.
   - `result.json`: exit status and pointers to the other files.

The runner must not:

- Read the task's oracle or ground truth. They are never mounted into the
  container.
- Change the instruction. The prompt is passed through verbatim.
- Add coaching text anywhere.

### 7.2 Context budget

Harness-Bench fixes a 200K token input threshold. Syna's default budget is
250K, but on Go a background fetch would replace it with 75% of the model's
1M window, which is 750K. That would be unfair.

Inside Harness-Bench, the model endpoint is the local proxy, not the literal
Go URL. So Syna's Go detection returns false, the background fetch never
starts, and the configured 200K budget stays in force.

No core change is needed. The runner sets `context_budget_tokens=200_000`.

### 7.3 Go session headers through the proxy

Go requires `x-opencode-session` on every chat request. Syna sends it only
when the base URL is the literal Go URL. Through the proxy it would be
missing, and Go would reject the requests.

Fix in `src/syna/config.py`: add an opt-in for proxied Go traffic.

```python
OPENCODE_GO_SESSION_HEADERS_ENV = "OPENCODE_GO_SESSION_HEADERS"


def opencode_session_headers(session_id: str | None) -> dict:
    if not session_id:
        return {}
    if get_env().get(OPENCODE_GO_SESSION_HEADERS_ENV):
        return {"x-opencode-session": session_id}
    if not is_opencode_go_base_url(get_env().get("BASE_URL")):
        return {}
    return {"x-opencode-session": session_id}
```

This is a general proxy feature, not benchmark-specific logic. Any deployment
that fronts Go with a local proxy needs the same thing.

### 7.4 The responder

The benchmark profile allows every action tool, so approvals should not
happen. The responder is a safety net for two cases:

1. `ask_user`: answer honestly that no user is available.
2. An unexpected approval request: approve it and record it for review.

```python
def _benchmark_responder(question: str, choices: list[str]) -> str:
    if "Allow this call to " in question and "Allow this call" in choices:
        return "Allow this call"
    return (
        "The user is unavailable. Use your judgment and continue "
        "within the task's constraints."
    )
```

This is an environment response, not a prompt change. It does not coach.

### 7.5 Configuration profile

The entrypoint writes two files into `SYNA_HOME` before the session starts.

`.env`:

```
OPENROUTER_API_KEY=<placeholder; replaced by the proxy>
BASE_URL=<the proxy URL>
MODEL=<model id>
THINKING_EFFORT=high
VERIFIER_MODEL_EFFORT=high
```

`config.json`:

```json
{
  "config_version": 3,
  "timeout_ms": 200000,
  "max_output_tokens": 32768,
  "max_steps_per_turn": 150,
  "step_warning_remaining": 20,
  "context_budget_tokens": 200000,
  "enable_compaction": true,
  "auto_update": false,
  "tool_permissions": {
    "execute_command": "allow",
    "read_file": "allow",
    "edit_file": "allow",
    "web_search": "allow",
    "browser": "allow",
    "inspect_image": "allow",
    "speech_to_text": "allow",
    "text_to_speech": "allow",
    "text_to_image": "allow",
    "share_file": "allow",
    "process": "allow",
    "subagent": "allow"
  }
}
```

Notes:

- `max_output_tokens: 32768` matches the benchmark's formal budget.
- `max_steps_per_turn: 150` matches the benchmark's turn limit.
- `context_budget_tokens: 200000` matches the benchmark's context threshold.
- `auto_update: false` prevents runtime installs.
- Every action tool is `allow` because the container is the sandbox. The real
  safety boundary is the benchmark's mutation contract and grader.
- Bundled defaults fill in everything else. The data-home merge keeps them.

### 7.6 Excluded tools

`excluded_tools` removes tool schemas from the request without touching the
prompt. This mirrors how other harnesses in the benchmark disable toolsets.

General suite:

```python
GENERAL_EXCLUDED_TOOLS = (
    "web_search",
    "browser",
    "subagent",
    "speech_to_text",
    "text_to_speech",
    "text_to_image",
    "review_work",
    "share_file",
)
```

Multimodal suite keeps `browser` because its tasks verify browser-rendered
frontends:

```python
MULTIMODAL_EXCLUDED_TOOLS = (
    "web_search",
    "subagent",
    "speech_to_text",
    "text_to_speech",
    "text_to_image",
    "review_work",
    "share_file",
)
```

All other tools stay: `think`, `execute_command`, `read_file`, `edit_file`,
`inspect_image`, `ask_user`, `process`, `wait_for`.

---

## 8. Syna core changes

Two changes, both small and generally useful.

### 8.1 Separate runtime storage root

File: `src/syna/runtime.py`.

```python
@dataclass(frozen=True)
class RuntimeMode:
    unleashed: bool
    workspace: Path
    storage_root: Path | None = None


def configure_runtime(
    unleashed: bool,
    workspace: Path | str | None = None,
    storage_root: Path | str | None = None,
) -> None:
    root = Path(workspace or Path.cwd()).resolve()
    storage = Path(storage_root).resolve() if storage_root else None
    global _mode
    with _lock:
        _mode = RuntimeMode(bool(unleashed), root, storage)


def runtime_storage_path(*parts: str) -> Path:
    root = _mode.storage_root or (_mode.workspace / ".syna")
    return root.joinpath(*parts)
```

Existing callers pass no storage root, so their behavior is unchanged.

Why not just `SYNA_HOME`? `SYNA_HOME` is the data home: `.env`, `config.json`,
logs, session dumps. Runtime artifacts are a different concern and need their
own override.

### 8.2 Session-header opt-in

File: `src/syna/config.py`.

Add the env override shown in Section 7.3 and document it in the technical
description next to `x-opencode-session`.

---

## 9. Harness-Bench fork changes

All fork work happens in a local checkout of `Qihoo360/harness-bench`, pinned
to a known commit. The Syna repo does not vendor Harness-Bench.

### 9.1 Files to add

```text
docker/harnesses/syna/
  Dockerfile
  entrypoint.sh
  README.md
```

One file to edit:

```text
tools/harness_runtime.py
```

### 9.2 Register the harness

Add to `SPECS`:

```python
"syna": HarnessSpec(
    harness_id="syna",
    version="<syna-agent version>",
    image="harnessbench/syna:<version>",
    protocol="chat_completions",
    config_name="syna.json",
    docker_context=HARNESS_DOCKER_DIR / "syna",
    user="1000:1000",
    trace_complete=False,
),
```

`trace_complete` starts as false. Flip it to true after we prove the trace
export covers every request.

### 9.3 Config renderer

Add a `syna` branch to `render_harness_config()`. It emits a JSON document the
entrypoint turns into Syna's own config:

```json
{
  "schema_version": 1,
  "model": "<model>",
  "base_url": "<base_url>",
  "api_key_placeholder": "local-vllm-no-auth",
  "thinking_effort": "<effort>",
  "max_tokens": 32768,
  "context_window": 200000,
  "max_agent_turns": 150,
  "temperature": 1,
  "excluded_tools": ["web_search", "browser", "subagent", "speech_to_text", "text_to_speech", "text_to_image", "review_work", "share_file"],
  "go_session_headers": true,
  "workspace": "/workspace",
  "storage_root": "/state/syna",
  "data_home": "/state/syna-home"
}
```

The renderer does not need to know Syna's internal defaults. The entrypoint
maps this document into Syna's `.env` and `config.json`.

### 9.4 Dockerfile

```dockerfile
FROM python:3.12-slim-bookworm@sha256:<pinned-digest>

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash git ripgrep sqlite3 ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "syna-agent==<version>"

COPY docker/harnesses/syna/entrypoint.sh /opt/harness/bin/run
RUN chmod 0755 /opt/harness/bin/run

USER 1000:1000
ENTRYPOINT ["/opt/harness/bin/run"]
```

Design decisions:

- Pin the base image by digest, not tag.
- Pin the exact Syna version. The version is part of the experiment.
- No runtime installs. The contract forbids them.
- User `1000:1000` matches the controller's agent user.
- Browser tooling is a separate multimodal image variant, built later with
  Playwright and Chromium. The general suite does not need it.

### 9.5 Entrypoint

```bash
#!/usr/bin/env bash
set -euo pipefail

: "${HARNESSBENCH_PROMPT:?}"
: "${HARNESSBENCH_CONFIG:?}"
: "${HARNESSBENCH_WORKSPACE:?}"
: "${HARNESSBENCH_STATE:?}"
: "${HARNESSBENCH_TRACE:?}"

DATA_HOME="${HARNESSBENCH_STATE}/syna-home"
STORAGE_ROOT="${HARNESSBENCH_STATE}/syna-runtime"
SESSION_ID="syna-$(date -u +%Y%m%dT%H%M%SZ)-$$"

mkdir -p "${DATA_HOME}" "${STORAGE_ROOT}" "${HARNESSBENCH_TRACE}"

# Write .env from the rendered config. Never print the real key.
python3 - "${HARNESSBENCH_CONFIG}" "${DATA_HOME}" <<'PY'
import json, pathlib, sys
config_path, data_home = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
config = json.loads(config_path.read_text(encoding="utf-8"))
lines = [
    f"OPENROUTER_API_KEY={config['api_key_placeholder']}",
    f"BASE_URL={config['base_url']}",
    f"MODEL={config['model']}",
    f"THINKING_EFFORT={config['thinking_effort']}",
    "OPENCODE_GO_SESSION_HEADERS=true",
]
(data_home / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

# Write config.json. Bundled defaults fill in the rest.
python3 - "${HARNESSBENCH_CONFIG}" "${DATA_HOME}" <<'PY'
import json, pathlib, sys
config_path, data_home = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
hb = json.loads(config_path.read_text(encoding="utf-8"))
syna_config = {
    "config_version": 3,
    "timeout_ms": 200000,
    "max_output_tokens": hb["max_tokens"],
    "max_steps_per_turn": hb["max_agent_turns"],
    "step_warning_remaining": 20,
    "context_budget_tokens": hb["context_window"],
    "enable_compaction": True,
    "auto_update": False,
    "tool_permissions": {name: "allow" for name in (
        "execute_command", "read_file", "edit_file", "web_search", "browser",
        "inspect_image", "speech_to_text", "text_to_speech", "text_to_image",
        "share_file", "process", "subagent",
    )},
}
(data_home / "config.json").write_text(
    json.dumps(syna_config, indent=2) + "\n", encoding="utf-8"
)
PY

prompt="$(<"${HARNESSBENCH_PROMPT}")"

set +e
SYNA_HOME="${DATA_HOME}" python3 -m syna.benchmarks \
    --instruction-stdin \
    --workspace "${HARNESSBENCH_WORKSPACE}" \
    --storage-root "${STORAGE_ROOT}" \
    --session-id "${SESSION_ID}" \
    --excluded-tools "$(python3 -c 'import json,sys; print(",".join(json.load(open(sys.argv[1], encoding="utf-8"))["excluded_tools"]))' "${HARNESSBENCH_CONFIG}")" \
    --trace-dir "${HARNESSBENCH_TRACE}" \
    <<<"${prompt}" \
    > >(tee "${HARNESSBENCH_TRACE}/stdout.log") \
    2> >(tee "${HARNESSBENCH_TRACE}/stderr.log" >&2)
status=$?
set -e

chmod -R a+rX "${HARNESSBENCH_TRACE}" 2>/dev/null || true
exit "${status}"
```

Notes:

- `SYNA_HOME` is the data home. `--storage-root` is where runtime artifacts
  go. They are different roots on purpose.
- The instruction comes in on stdin, so task text with quotes or special
  characters cannot break the shell.
- The `chmod` is best effort. The controller also handles trace permissions.

### 9.6 Image policy

- Pin the base image by digest.
- Pin `syna-agent==<exact version>`.
- Label the image with the Syna version and adapter commit. The controller
  already computes a source hash from the build context.
- Multimodal gets its own image tag. General is the default.

---

## 10. End-to-end flow

```text
1. Controller loads the task and creates fresh /workspace, /runtime, /state.
2. Controller renders the prompt with container paths.
3. Controller renders the Syna config.
4. Controller starts the accounting proxy, upstream is OpenCode Go.
5. Controller runs the Syna image with the contract mounts.
6. Entrypoint writes Syna's .env and config.json and creates the storage root.
7. Entrypoint runs one headless session in local-execution mode.
   - Model calls go through the proxy to Go. Usage is recorded.
   - Tool calls act on /workspace. Runtime files go to /state/syna-runtime.
   - Events, messages, and usage go to /trace.
8. Session finishes, or the watchdog or step budget ends it.
9. Entrypoint writes trace files and exits with the session status.
10. Controller hashes the workspace and enforces the mutation contract.
11. Controller mounts the frozen workspace into the offline grader.
12. Grader runs the deterministic oracle.
13. Controller applies safety gates and writes the score.
14. Controller writes result.json, summary, and dashboard.
```

---

## 11. Costs and budget gates

All costs here are model tokens at list prices. GPU and cloud charges are
separate. Ranges come from other harnesses, not from Syna.

### 11.1 Unit prices

From the OpenCode Go models endpoint:

| Model | Fresh input / 1M | Cached read / 1M | Output / 1M |
| --- | ---: | ---: | ---: |
| `glm-5.3-flash` | $0.15 | $0.03 | $0.50 |
| `kimi-k3.1-pro` | $2.00 | $0.20 | $10.00 |

Kimi also charges $2.00/1M for cache writes. Reasoning effort changes token
use, not unit prices.

### 11.2 Reference costs from the paper

The paper's formal runs use high effort. Each cell shows the mean across
seven existing harnesses, then the lowest to highest harness result.

| Model | 274 general | 26 multimodal | All 300 |
| --- | ---: | ---: | ---: |
| GLM Flash high | $12.25 ($2.41 to $28.88) | $5.08 ($0.81 to $12.59) | $17.33 ($3.22 to $41.47) |
| Kimi K3.1 Pro high (proxy) | $81.59 ($57.21 to $104.59) | $40.32 ($15.47 to $52.21) | $121.92 ($72.68 to $156.80) |

The Kimi row is a proxy. The paper measured the original K3, not K3.1 Pro.
K3.1 Pro's prices are exactly two thirds of K3's, so the cost was scaled by
two thirds. Token use may differ. Treat the Kimi numbers as rough.

GLM general tasks averaged about 393K tokens per task, about 108M tokens
across 274 tasks.

### 11.3 Budget gates

Paid runs need explicit approval and a spend cap, same as the existing eval
runner.

| Stage | Cap |
| --- | --- |
| Offline tests | $0, mock model |
| One canary task, one model | $1 |
| Two canary tasks | $2 total |
| Full general suite, GLM | $35 |
| Full general suite, Kimi | $130 |
| Multimodal suite, GLM | $15 |
| Multimodal suite, Kimi | $60 |

### 11.4 Go allowance

The dollar figures are usage equivalents, not always cash. Go's allowance,
assuming one model only:

| Model | Go monthly | Go Plus monthly | Go 5-hour | Go Plus 5-hour |
| --- | ---: | ---: | ---: | ---: |
| GLM Flash | $60 | $180 | $12 | $36 |
| Kimi K3.1 Pro | $60 | $120 | $12 | $24 |

Weekly limits are half the monthly. Models share one allowance.

- GLM general suite fits Go monthly, but maybe not one 5-hour window.
- Kimi general suite exceeds Go monthly and does not fit the Go Plus weekly
  window.
- Multimodal adds to the same shared allowance.

---

## 12. Tests and acceptance

### 12.1 Offline tests

| # | Test | Asserts |
| --- | --- | --- |
| T1 | Storage default | Runtime paths stay under `<workspace>/.syna` with no override. |
| T2 | Storage override | With `storage_root`, runtime paths go there and workspace is unchanged. |
| T3 | No workspace pollution | After a mocked tool run with override, no `.syna` in the workspace. |
| T4 | Header default Go | Header sent for the literal Go URL. |
| T5 | Header default non-Go | No header for a non-Go URL. |
| T6 | Header override | Header sent for a non-Go URL when the env var is set. |
| T7 | Runner completion | Mock model: final reply captured, status completed, usage recorded, budget is 200000. |
| T8 | Runner timeout | Watchdog fires: status cancelled, timed_out true. |
| T9 | Runner tool error | Tool failure still closes the session and captures events. |
| T10 | Trace export | The three trace files exist with expected fields. |
| T11 | Config materialization | Entrypoint writes the exact `.env` and `config.json`. |
| T12 | Excluded tools | Schemas absent for the declared set. |

### 12.2 Live acceptance

| # | Check | Passes when |
| --- | --- | --- |
| A1 | Canary, GLM Flash high | Session completes, workspace has deliverables, no `.syna` in workspace, proxy records usage, oracle returns a score. |
| A2 | Canary, Kimi high | Same, with correct session headers. |
| A3 | Full general suite, GLM high | All 274 tasks produce results, no harness-side infrastructure errors, scores aggregate. |
| A4 | Full multimodal suite, GLM high | Browser works inside the container and frontends verify. |

### 12.3 Reporting

Every result states:

```text
Syna <version> | <model> @ <effort> | Harness-Bench <suite>
Adapter <commit> | Prompt hash | Tool schema hash
Score | R0.8 | R1 | Tokens/task | Cost/task
Timeouts | Protocol errors | Model errors | Infra errors
Measured inside the task container in local-execution mode.
```

---

## 13. Risks

| Risk | Fix |
| --- | --- |
| `.syna` in workspace trips the mutation gate | Storage root override, T3. |
| Missing session headers through proxy | Env opt-in, T6. |
| Context budget silently becomes 750K | Proxy URL prevents the Go fetch; T7 asserts 200000. |
| Syna asks the user and stalls | Neutral responder, A1. |
| Task needs public web | Excluded by declared config; report honestly. |
| Long-running task needs GPU or long process | `process` tool with runtime cap; task timeout governs. |
| Malformed tool calls exhaust the step budget | Existing retry and cleanup logic; report honestly. |
| Image bloat slows builds | Browser tooling only in the multimodal image. |
| Version drift | Pin the exact Syna version and record it in every result. |

---

## 14. Implementation order

1. Core storage-root change plus tests.
2. Headless runner plus tests, mock model.
3. Session-header opt-in plus tests.
4. Fork setup and base image builds.
5. Syna image, entrypoint, registration.
6. One canary task, one model. Paid, gated.
7. Fix mechanics only, then freeze the configuration.
8. Full general suite. Paid, gated.
9. Multimodal image, canary, suite. Paid, gated.

Steps 1 to 3 are normal Syna work and useful on their own. Steps 4 to 9 live
in the fork.

---

## 15. Open questions

None block implementation.

1. Which model first? GLM Flash is recommended. Kimi second.
2. Fork or upstream PR? Start local. Upstream later if wanted.
3. Multimodal image timing? After the general suite.
4. Trajectory export? Optional. The trace files are enough for scoring.

---

## 16. Files touched

### Syna repo

| File | Change |
| --- | --- |
| `src/syna/runtime.py` | Add `storage_root`. |
| `src/syna/config.py` | Add session-header env opt-in. |
| `src/syna/benchmarks.py` | New headless runner. |
| `tests/test_runtime.py` | Storage tests T1 to T3. |
| `tests/test_config.py` | Header tests T4 to T6. |
| `tests/test_benchmarks.py` | Runner tests T7 to T12. |
| `docs/technical_description.md` | Document both core changes. |

### Harness-Bench fork

| File | Change |
| --- | --- |
| `docker/harnesses/syna/Dockerfile` | New. |
| `docker/harnesses/syna/entrypoint.sh` | New. |
| `docker/harnesses/syna/README.md` | New. |
| `tools/harness_runtime.py` | Add spec and renderer branch. |

### Untouched

- Syna's prompt and tool descriptions.
- Syna's tool behavior and protocol layer.
- Harness-Bench's tasks, grader, and controller.
