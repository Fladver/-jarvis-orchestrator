# Working on Jarvis Orchestrator

Preserve the invariants in docs/architecture.md. A worker saying 'done' never
replaces a configured verification process. Keep repository state, process
ownership, usage and recovery observable and durable.

Use Python 3.11+ standard library for the runtime. Runtime dependencies require
a concrete reason. Tests use unittest and isolated temporary Git repositories;
never use a real model account, user Codex home or project for regression tests.

Run `python -m unittest discover -s tests -v` after meaningful changes. Add a
regression for concurrency, recovery, budget, verification or data-loss fixes.
Do not silently weaken a failing check. Update the consolidated architecture,
audit mapping and user documentation when a contract changes.

Do not remove dirty or unmerged worktrees automatically. Do not widen worker
permissions. Do not use an unscoped 'latest session' heuristic for recovery.
Never publish credentials, private run prompts, model responses or runtime DBs.

Keep commits focused, preserve upstream provenance, and push completed changes
when the user has authorized repository work. Do not modify unrelated repos.
