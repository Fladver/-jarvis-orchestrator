# Setup and recovery

`jarvis setup` connects the installed Jarvis MCP server and skill, detects the
current project, and records its checks outside the checkout. It reuses Codex's
existing login without reading or copying credentials. `jarvis doctor` checks
tool versions/help only. `jarvis inspect` shows detected checks and missing tools.

Setup does not install a project's dependencies, execute its scripts, make a
Git commit, stash changes, or overwrite user configuration. A project needs a
committed, clean source checkout when preparing/executing a plan. Explain the
actual dirty files; do not discard them. If no useful check exists, establish a
real test/build command with the operator instead of an always-passing fallback.

`jarvis watch RUN_ID` reads live progress. `jarvis cancel RUN_ID` stops owned
workers cooperatively. `jarvis resume RUN_ID` recovers saved work under the
original budgets. Conflicting or edited worktrees remain available for review.

An independent reviewer must return the structured verdict described in its
task prompt. `changes_requested` fails the gate. A report is qualitative
evidence; executable final checks are still required on the accepted commit.

Use `jarvis update --revision vX.Y.Z` for an explicitly chosen published release.
`jarvis disconnect` removes only Jarvis-owned Codex integration. `jarvis uninstall`
also removes owned launchers. Saved runs and worktrees remain; edited owned
files or conflicting configuration stop removal instead of being overwritten.

macOS process management is experimental and needs the optional `macos` extra
(psutil). Linux uses /proc identities; Windows uses Job Objects and process
creation receipts. None of these substitutes for the Codex sandbox or makes
arbitrary local check commands safe to run on an untrusted repository.
