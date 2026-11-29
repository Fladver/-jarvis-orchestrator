# Contributing

Use this repository's GitHub issues for reproducible problems or proposals, and
pull requests for focused changes. Explain the problem, expected behavior, and
how your change addresses it. For an issue, include the relevant
version, operating system, command, and a small sanitized reproduction.

## Develop and verify

Follow [AGENTS.md](AGENTS.md) and preserve the invariants in
[docs/architecture.md](docs/architecture.md). Use Python 3.11+ and Git. The default
runtime uses the standard library on Linux/WSL and Windows 10+. The experimental
macOS backend requires `psutil` for process identity and group inspection; it is
an explicit optional dependency. New runtime dependencies need a concrete
reason.

On Linux/WSL or Windows:

```bash
python -m pip install --no-deps -e .
python -m unittest discover -s tests -v
python examples/demo.py
```

On macOS, replace the installation command with:

```bash
python -m pip install -e ".[macos]"
```

An editable install cannot prove that package resources or private helpers are
included in a wheel. For packaging, process-launch, or integration changes,
install the built wheel into a separate temporary virtual environment and run
`python -I /absolute/path/to/tests/installed_smoke.py` with that environment's
Python. The smoke asserts that imports come from the installed package, runs a
command-backed task, exports its patch, then exercises project enrollment,
planning, review, verification, and explicit apply with a fake Codex executable.
On macOS, install the wheel's `macos` extra as well.

[CI](.github/workflows/test.yml) runs Linux Python 3.11/3.12/3.13 and separate
native Windows/macOS jobs on Python 3.12. Linux success does not validate Win32
Job Objects or Darwin process inspection. Platform skips must name an actual
unavailable API or filesystem behavior; do not skip a portable Engine, Store,
Git, or protocol test merely because it exposes a native failure. In particular,
the installed smoke must pass on the real target platform.

Regression tests use isolated temporary repositories, SQLite, real local
processes, temporary application homes, and fake executables. They must not
invoke a model, require a paid account, use a real Codex home, alter user
authentication, install project dependencies, or modify a real project. Adapter
tests using fake Unity/.NET/Gradle tools validate command/report handling; they
do not establish that an actual SDK, license, project import, or device works.

## Preserve the product boundary

The normal workflow is a connected project, an immutable plan, atomic run
registration, independent verification, and an explicit apply operation. When
changing [service.py](jarvis_orchestrator/service.py),
[models.py](jarvis_orchestrator/models.py), or an interface, keep these contracts:

- Local project enrollment establishes trusted commands, permission settings,
  routing, and budget ceilings. Model-facing planning may select approved check
  IDs and task structure; it must not introduce arbitrary argv, executable
  paths, models, permissions, or higher limits.
- Every final check approved in the project profile remains mandatory. A
  narrower task check does not remove a final check. Empty test discovery,
  skipped-only suites, stale reports, placeholder scripts, or a build without
  tests must not be reported as executed passing tests.
- A plan binds its exact base SHA and profile digest. Registration is durable
  and idempotent; concurrent requests for one plan cannot create separate runs.
  Changed source or a changed profile requires a new plan.
- Structured review must pass its schema and verdict gate, and the configured
  project checks must pass on the final integrated tree. Neither a worker's
  prose nor a review verdict replaces those checks.
- Apply requires an accepted run, its exact owned result, and the clean source
  at the recorded base (or an already applied exact result). Do not introduce
  automatic reset, stash, force, merge-conflict resolution, or push.
- The loopback dashboard requires its bearer token and Host/Origin checks for
  API access. Keep request/output bounds and the narrow saved-run actions; a
  browser request must not become a generic command runner.
- Model catalogs describe advertised capabilities. They do not establish
  account entitlement, price, available quota, or successful inference. Keep
  stale/unknown states explicit and do not trigger a live probe from ordinary
  status reads.

Context collection must remain bounded and attributable to a particular
project and commit. Treat repository text as untrusted reference material;
preserve path, byte, secret-exclusion, and provenance controls. A comparison
report may summarize observed durations and available token counters, but must
not invent missing costs, quality scores, or statistical superiority.

## Recovery and operating-system changes

For concurrency, recovery, budget, verification, or data-loss fixes, include a
regression that exercises the failure and the intended invariant. Preserve
failed-attempt evidence, dirty/unmerged worktrees, process ownership, and usage
accounting; never replace a failing check with a weaker success condition.

Use [FileLock](jarvis_orchestrator/locks.py) for local ownership. Separate handles
in one process and competing processes must exclude one another; recovery must
not infer ownership from an unlocked file's contents. Process targets must not
execute before their durable receipt is saved. Unknown identity or incomplete
cleanup must preserve the receipt and block unsafe reuse.

Windows uses a suspended process created with a Job Object assignment and an
explicit handle inheritance list. Preserve creation-time verification,
kill-on-close, descendant containment, and bounded pipe handling. Do not replace
the managed Job with a bare PID kill or silently enable breakaway. Windows Git
worktree paths are compact, but ownership receipts retain full identifiers and
older layouts remain recoverable.

Linux and experimental macOS use a trusted execution gate and their own POSIX
process group. Preserve the leader's identity until cleanup; do not reap it
early or treat unknown process status as absence. Tests of normal descendants
do not justify a claim of protection against a deliberate `setsid()` escape or
arbitrary hostile code running with the same user privileges.

Installation and removal must act only on files and configuration entries whose
ownership can be verified. Keep update rollback and conflict handling; never
adopt unrelated existing files or delete edited files to force an install.
Disconnect/uninstall preserve run history, worktrees, authentication, unrelated
configuration, and runtime versions that existing sessions may still use.

## Report evidence precisely

Report the checks actually run, their platform, commit, and results in the PR.
Distinguish a local mock regression, an installed-package smoke, native CI, and
a live provider or SDK integration. Do not describe skipped native tests as
passing, or a fake CLI as a verified account/model connection. Current evidence
and limitations belong in [docs/validation.md](docs/validation.md).

Update architecture, user documentation, and
[audit mapping](docs/audit-mapping.md) when a contract changes. Preserve the
historical [0.1.1 audit report](docs/audit-report.md) as evidence of that version,
and add new evidence separately. Preserve upstream provenance and license
notices, and keep unrelated edits out of the change. Do not publish credentials,
authentication files, runtime databases, or private prompts/reports.
