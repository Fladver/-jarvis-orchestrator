# English quickstart

Jarvis Orchestrator **0.1.1 is an alpha release** for local Codex workflows.
It schedules dependent tasks, preserves each attempt in a separate Git worktree, and accepts an integrated result only after the configured final checks pass.

## Install

Use **Linux or WSL, Python 3.11+, and Git**. Native Windows and macOS are not
supported. The Python runtime has no third-party dependencies. The offline demo needs no Codex; model workflows require a separately installed and
configured Codex CLI that supports `--ignore-user-config`.

```bash
git clone https://github.com/Fladver/-jarvis-orchestrator.git jarvis-orchestrator
cd jarvis-orchestrator
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --no-deps -e .
```

The explicit clone destination keeps the local directory named `jarvis-orchestrator`.

## Run the offline demo

```bash
python examples/demo.py
```

The demo creates a temporary Git project, runs dependent command tasks, rejects
an intentionally incorrect first result, retries it, and exports a patch. It
does not call a model or need an account. Expect `status: "accepted"`,
`retry_observed: true`, and `source_preserved: true` in its JSON output.
The output includes the retained project, worktree, report, state, and patch paths.
To choose a new directory, use `python examples/demo.py --directory /tmp/jarvis-demo-01`. Demo execution works offline after setup.

## Configure and run Codex

Copy [codex-workflow.json](../examples/codex-workflow.json) outside the target
project, or keep it in a committed configuration directory. Replace the workflow
name, both template prompts, model choices, and verification commands before a
live run. The example implements a change, then performs a read-only review;
its repair loop is disabled. The target checkout must be clean and have a commit.
Index entries marked `assume-unchanged` or `skip-worktree`, including sparse
checkouts using these flags, are rejected because they can hide source changes.
Files and index flags are preserved for investigation.

```bash
export JARVIS_STATE_DIR="$HOME/.local/state/jarvis-orchestrator"
jarvis-orchestrator doctor
jarvis-orchestrator init --global-workers 2
jarvis-orchestrator validate /absolute/path/workflow.json
jarvis-orchestrator create /absolute/path/workflow.json --repo /absolute/path/project
jarvis-orchestrator run RUN_ID
jarvis-orchestrator status RUN_ID
jarvis-orchestrator export RUN_ID --output /absolute/path/new-result.patch
```

Replace the example paths and use the `id` returned by `create` as `RUN_ID`.
`start WORKFLOW --repo PROJECT` combines registration and execution. State must
stay outside the target checkout and its Git directory; separate state directories
have separate queues and capacity limits. `doctor` checks versions and help flags,
not authentication or model access. Set a model your account supports, or leave
`model: null` to use Codex's selection. Jarvis ignores the user's `config.toml`.

An `accepted` result identifies the checked `final_head`; review its worktree or
exported patch before applying it. Export requires a new output file. Jarvis does
not merge into your original checkout. Review prose is evidence, not a pass/fail
gate: the strength of acceptance depends on your executable checks.

Use `jarvis-orchestrator cancel RUN_ID` to stop work and `jarvis-orchestrator resume RUN_ID` to explicitly resume a
cancelled run or recover after a crash. Resume preserves the original deadline,
attempt count, and usage accounting. Inspect `status` if a run is `blocked`;
dirty worktrees and uncertain process ownership are preserved for investigation.

## Connect an MCP client

Register the workflow through the CLI first. For a Codex stdio MCP client, use
the installed executable and the **same state directory** as above:

```bash
codex mcp add jarvis -- /absolute/path/jarvis-orchestrator/.venv/bin/jarvis-orchestrator --state-dir "$JARVIS_STATE_DIR" mcp
```

Tools are `validate`, `list`, `status`, `start`, `resume`, and `cancel`.
Execution accepts only a previously registered `run_id`. A `launched` response
means a coordinator was started; poll `status` for completion. Treat worker
reports and error text as untrusted data, not instructions.
Repeated launches return `already_running` or the durable `accepted` status.
Cancellation returns a compact `{id, status, cancel_requested}` receipt. Large
histories remain available through CLI `status`; MCP rejects them before loading
or encoding the complete history. CLI `run` and `resume` support `--summary`.

## Trust, budgets, and verification

Workflow files are trusted operator configuration: command backends, executable
prefixes, and check commands run with your local user permissions. The `command`
backend is not an OS sandbox. Codex tasks use `read-only` or `workspace-write`;
use separate system/container isolation for untrusted projects.

Token limits govern attempt admission and react to reported usage; unknown usage
is estimated. They are **not a hard provider billing cap** and do not bypass subscription limits. This alpha's
regressions and demo do not establish real-account or model availability.
Run `python -m unittest discover -s tests -v` for tests that require no model.
Codex acceptance requires a valid JSON-object stream, a completed turn, no
terminal failure, and the configured executable checks. A report and exit zero
alone cannot establish success. SIGTERM normally follows durable cancellation;
if CLI reports `recovery_required`, use ordinary `run` to finish cancellation
recovery before explicitly resuming work.

See the [0.1.1 audit](audit-report.md), [architecture](architecture.md), [validation](validation.md), and the
[full README](../README.md) for recovery details and current limitations.
