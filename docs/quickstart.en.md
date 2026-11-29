# Jarvis 0.2.0 quickstart

Jarvis is an **alpha** tool for substantial Codex development tasks: isolated
workers, executable checks, independent review and durable recovery. Small
edits and explanations can stay in ordinary Codex.

## Install once

Requirements: **Python 3.11+, Git and an existing Codex CLI installation** with
`--ignore-user-config`. Existing Codex authentication is reused; Jarvis has no
separate account. The installer does not install system tools or project dependencies.

```bash
git clone --branch v0.2.0 --depth 1 https://github.com/Fladver/-jarvis-orchestrator.git jarvis-orchestrator
cd jarvis-orchestrator
```

On Linux/WSL: `sh install.sh`. On Windows PowerShell: `.\install.ps1`.
Native Windows does not need WSL. On macOS the shell installer adds psutil;
**macOS support is experimental**.

From that tagged checkout, Windows can also invoke the same installer directly
through Python, without changing PowerShell execution policy:

```powershell
py -3 .\jarvis_orchestrator\resources\installer.py --source . --revision v0.2.0
```

Installers fetch the pinned `v0.2.0` release, create a private versioned Python
environment, register the skill and stdio MCP server, and print the launcher
path. `--revision` / `-Revision` selects another release tag or full commit.
`--source .` / `-Source .` explicitly installs a local checkout instead.

## Connect a project

In your own Git project, run:

```bash
jarvis setup
```

Review the detected checks, then use Codex in that directory as usual:

> Fix settings being lost after a restart, add a regression test, and verify the result.

The skill prepares an appropriate task graph using the current Codex session.
It launches Jarvis for substantial work, polls actual state, inspects verification
and applies accepted changes when authorized by the request. It does not publish
or push implicitly. The checkout must be clean and committed when planning.
Setup can run beforehand and preserves dirty files.

Direct CLI usage:

```bash
jarvis ask "Fix settings persistence and add a regression test" --apply
jarvis dashboard
```

The direct command defaults to one implementer plus an independent read-only
reviewer, using enrolled checks. Without `--apply`, results stay in a separate
worktree. `--background` requires a separate later `apply`.

The panel binds only to loopback and uses a private session-token URL. It shows
real tasks, checks, reports, observed/estimated token accounting and artifacts.
Cancel, resume and apply use the same durable engine.

| Need | Command |
| --- | --- |
| Inspect project detection | `jarvis inspect` |
| Diagnose tool versions without a model | `jarvis doctor` |
| Preview a plan | `jarvis plan "Describe the change"` |
| Execute the preview | `jarvis execute PLAN_ID --apply` |
| Watch work | `jarvis watch RUN_ID` |
| Read complete evidence | `jarvis status RUN_ID` |
| Cancel / recover | `jarvis cancel RUN_ID` / `jarvis resume RUN_ID` |
| Apply a verified result | `jarvis apply RUN_ID` |
| Export a new patch file | `jarvis export RUN_ID --output result.patch` |

`accepted` identifies the exact commit on which final checks passed. Ordinary
balanced/quality plans also require a valid passing structured reviewer verdict.
Acceptance does not establish correctness beyond those checks.

Apply requires an accepted enrolled-project run, a clean source checkout and
the original base SHA. It performs a local fast-forward. Changed files or HEAD
cause refusal with both versions preserved. Resume retains the original
deadline, attempt and token limits; it does not override rejected reviews.

## Detection, models and limits

Adapters cover unittest/pytest, JS/TS scripts, Cargo, .NET, Gradle/Android and
Unity EditMode/PlayMode. Discovery reads bounded tracked metadata without running
scripts. A launcher does not prove installed dependencies, a license or a passing
build. Empty/all-skipped supported test reports fail rather than silently passing.

Select checks with `jarvis setup --check CHECK_ID`; provide a Unity Editor with
`--unity-editor`. Generated plans cannot remove enrolled final checks.
Nonstandard layouts may need an [explicit workflow](../examples/codex-workflow.json).

Modes are economy, balanced and quality. Economy uses smaller limits and omits
the automatically added final reviewer. `model: null` uses the worker CLI default:
workers ignore user config, so this is not the user's configured model. Use
`jarvis setup --model MODEL_ID` for an explicit choice.

`jarvis capabilities --refresh` explicitly reads catalog/available rate-limit
metadata without generation or login. A catalog is not proof of entitlement,
pricing or worker-provider compatibility. Observed tokens, unreported estimates
and reservations stay separate. Local limits are not hard billing caps.

## Anti-use-cases

- Tiny edits where coordination costs more than the change.
- Quality guarantees without meaningful executable acceptance criteria.
- Hostile repositories or arbitrary commands on your ordinary machine:
  worktrees and command-shape validation are not OS sandboxes.
- Subscription-limit bypass, guaranteed savings or automatic production publishing.
- Uncommitted editor state, distributed scheduling, or exact continuation of
  an interrupted model session from its last token.

`jarvis validate workflow.json` reports common destructive-command patterns
without execution. `--strict-warnings` returns 3 for warning-level findings.
Absence of warnings is never proof of command safety.

## Measure, update, remove

`jarvis benchmark-prepare PLAN_ID` creates a queued single-Codex reference and a
Jarvis run with the same base/checks; it starts no models. After explicitly running
both, `jarvis benchmark BASELINE_ID JARVIS_ID` compares eligible results and
actual time/observed tokens without invented prices or quality scores.

`jarvis update --revision v0.2.0` installs a pinned release. `jarvis disconnect`
removes owned Codex integration. `jarvis uninstall` also removes owned launchers
and PATH entries, preserving history, worktrees and potentially referenced
runtimes. User-edited managed files cause a conflict instead of being overwritten.
Other Codex settings and auth are preserved.

Default state: `~/.local/state/jarvis-orchestrator` on Linux/macOS, or
`%LOCALAPPDATA%\JarvisOrchestrator\state` on Windows. Override with
`JARVIS_STATE_DIR` or global `--state-dir`. Keep it outside the source checkout
and Git directory. Separate state directories have separate queues and limits.

The JSON CLI remains available as `jarvis-orchestrator`; new friendly commands
accept `--json`. See [architecture](architecture.md), [validation](validation.md),
[audit mapping](audit-mapping.md) and [README](../README.md) for precise boundaries.
