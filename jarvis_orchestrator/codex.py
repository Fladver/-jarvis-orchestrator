"""Explicit Codex CLI policy and observed usage normalization.

Child markers prevent cooperative recursive orchestration. They are not a
security boundary against malicious executable code that removes its markers.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping


_OPERATIONAL_ENV = frozenset({
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "TEMP", "TMP",
    "LANG", "TERM", "COLORTERM", "NO_COLOR", "CODEX_HOME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
})
_AUTH_ENV = frozenset({"OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"})
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})


def worker_environment(
    inherit_auth_env: bool = False,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Keep operational variables and optional API auth, never all parent env.

    CODEX_HOME is retained for existing login state. The CLI separately ignores
    user config; this function does not copy or inspect authentication files.
    """
    if not isinstance(inherit_auth_env, bool):
        raise ValueError("inherit_auth_env must be boolean.")
    original = os.environ if source is None else source
    allowed = _OPERATIONAL_ENV | (_AUTH_ENV if inherit_auth_env else frozenset())
    result = {key: value for key, value in original.items()
              if isinstance(key, str) and isinstance(value, str)
              and (key.upper() in allowed or key.startswith("LC_"))}
    result["JARVIS_ORCHESTRATOR_CHILD"] = "1"
    result["JARVIS_CHILD"] = "1"
    return result


def build_codex_argv(
    prefix: list[str],
    cwd: str | Path,
    output_path: str | Path,
    sandbox: str,
    model: str | None = None,
    reasoning_effort: str = "medium",
) -> list[str]:
    if not isinstance(prefix, list) or not prefix or any(
        not isinstance(arg, str) or not arg or "\x00" in arg for arg in prefix
    ):
        raise ValueError("Codex command prefix must be a nonempty argv list.")
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError("Only read-only and workspace-write worker sandboxes are allowed.")
    if reasoning_effort not in _EFFORTS:
        raise ValueError("Unsupported reasoning_effort.")
    if model is not None and (not isinstance(model, str) or not model.strip() or "\x00" in model):
        raise ValueError("model must be a nonempty string or None.")
    # Prefix is an operator-controlled executable+arguments (also used by test
    # fake CLIs), never generated from a worker response. Reject common policy
    # bypass switches rather than allowing a contradictory launch accidentally.
    forbidden = (
        "--dangerously-", "--approve-for-me", "--yolo", "--remote", "--add-dir",
        "--profile", "--trust", "--sandbox", "--config", "--ask-for-approval",
        "--enable", "--disable", "--ignore-rules", "--cd", "--worktree",
    )
    short_overrides = ("-c", "-s", "-a", "-p", "-C")
    if any(arg.startswith(forbidden) or arg.startswith(short_overrides) for arg in prefix[1:]):
        raise ValueError("Codex command prefix contains a policy override; configure policy through Jarvis instead.")
    args = [
        *prefix, "--ask-for-approval", "never", "exec", "--json", "--color", "never",
        "--ignore-user-config", "--sandbox", sandbox,
        "--cd", str(Path(cwd).resolve()),
        "--output-last-message", str(Path(output_path).resolve()),
        "--config", "sandbox_workspace_write.network_access=false",
        "--config", 'shell_environment_policy.inherit="core"',
        "--config", 'shell_environment_policy.set={JARVIS_CHILD="1",JARVIS_ORCHESTRATOR_CHILD="1"}',
        "--config", "model_reasoning_effort=" + json.dumps(reasoning_effort),
    ]
    if model is not None:
        args += ["--model", model]
    args.append("-")
    return args


def extract_usage(event: dict) -> int | None:
    """Return observed tokens for a Codex turn.completed event, or unknown.

    Cached input tokens are a subset of input_tokens, not an extra charge.
    Absence/malformed usage is distinct from a reported zero. Monetary billing
    and subscription quota are not derivable from this count.
    """
    if not isinstance(event, dict) or event.get("type") != "turn.completed":
        return None
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return None

    def count(value) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    if "total_tokens" in usage:
        return usage["total_tokens"] if count(usage["total_tokens"]) else None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if not count(input_tokens) or not count(output_tokens):
        return None
    return input_tokens + output_tokens
