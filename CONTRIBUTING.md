# Contributing

Use this repository's GitHub issues for reproducible problems or proposals, and
pull requests for focused changes. Explain the problem, expected behavior, and how your change addresses it. For an issue, include the relevant
version, operating system, command, and a small sanitized reproduction.

## Develop and verify

Follow [AGENTS.md](AGENTS.md) and preserve the invariants in
[docs/architecture.md](docs/architecture.md). Use Linux or WSL and Python 3.11+.
Keep the runtime dependency-free unless an addition has a concrete justification.

```bash
python -m pip install --no-deps -e .
python -m unittest discover -s tests -v
python examples/demo.py
```

Regression tests use isolated temporary repositories, SQLite, real local
processes, and a fake Codex CLI. They must not invoke a model, require a paid
account, or change a user's authentication or project configuration.

For concurrency, recovery, budget, verification, or data-loss fixes, include a
regression that exercises the failure and the intended invariant. Preserve
failed-attempt evidence, dirty/unmerged worktrees, process ownership, and usage
accounting; never replace a failing check with a weaker success condition.

Report the checks actually run and their results in the PR. Update documentation
and audit mapping when behavior or a contract changes, and preserve provenance
and license notices. Keep unrelated edits out of the change. Do not publish
credentials, authentication files, runtime databases, or private prompts/reports.
