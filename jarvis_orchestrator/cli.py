"""JSON command-line interface for explicitly registered workflows."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from . import __version__
from .models import ValidationError, normalize_definition


MAX_DEFINITION_BYTES = 1_048_576
_MUTATIONS = frozenset({"init", "create", "start", "run", "resume", "cancel", "export"})
_STATUS_CODES = {"accepted": 0, "failed": 1, "blocked": 2, "exhausted": 3, "cancelled": 130}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValidationError(message)


def default_state_dir() -> Path:
    configured = os.environ.get("JARVIS_STATE_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".local" / "state" / "jarvis-orchestrator"


def assert_operator() -> None:
    """Workers may inspect state but may not recursively launch coordinators."""
    if os.environ.get("JARVIS_CHILD") == "1" or os.environ.get("JARVIS_ORCHESTRATOR_CHILD") == "1":
        raise ValidationError("Mutating orchestrator commands are unavailable inside a Jarvis worker")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def load_definition(path: str | Path) -> dict:
    try:
        with Path(path).expanduser().open("rb") as stream:
            encoded = stream.read(MAX_DEFINITION_BYTES + 1)
    except OSError as error:
        raise ValidationError(f"Unable to read workflow JSON: {error.strerror}") from error
    if len(encoded) > MAX_DEFINITION_BYTES:
        raise ValidationError("Workflow JSON exceeds the 1 MiB limit")

    def invalid_constant(_value):
        raise ValidationError("Workflow JSON contains a non-finite number")

    try:
        raw = json.loads(encoded.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=invalid_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValidationError("Workflow must be valid UTF-8 JSON") from error
    return normalize_definition(raw)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="jarvis-orchestrator", description="Run verified, bounded workflows in isolated Git worktrees.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir(), help="State directory (or JARVIS_STATE_DIR)")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("validate", help="Validate a workflow without opening state").add_argument("workflow", type=Path)
    for name in ("create", "start"):
        command = commands.add_parser(name, help="Register a workflow" if name == "create" else "Register and execute a workflow")
        command.add_argument("workflow", type=Path)
        command.add_argument("--repo", type=Path, required=True)
    for name in ("run", "resume", "status", "cancel"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
    commands.add_parser("list", help="List registered runs")
    command = commands.add_parser("export", help="Export the integration diff as a patch")
    command.add_argument("run_id")
    command.add_argument("--output", required=True, type=Path)
    command = commands.add_parser("init", help="Initialize state and configure the global worker limit")
    command.add_argument("--global-workers", type=int, default=2)
    commands.add_parser("doctor", help="Check installed tools without authenticating or invoking a model")
    commands.add_parser("mcp", help="Serve MCP over newline-delimited JSON-RPC on stdio")
    return parser


def _probe(argv: list[str]) -> tuple[bool, str]:
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=10, check=False)
    except FileNotFoundError:
        return False, "Executable not found"
    except subprocess.TimeoutExpired:
        return False, "Version/help probe timed out"
    except OSError:
        return False, "Could not execute version/help probe"
    if result.returncode != 0:
        return False, f"Version/help probe exited with code {result.returncode}"
    return True, result.stdout[:100_000]


def doctor() -> dict:
    """Only inspect tool versions/help; never read credentials or run a model."""
    checks = {
        "python": {"ok": sys.version_info >= (3, 11), "version": platform.python_version()},
        "platform": {"ok": sys.platform.startswith("linux"), "name": platform.system()},
    }
    git = shutil.which("git")
    git_ok, git_output = _probe([git, "--version"]) if git else (False, "Executable not found")
    checks["git"] = {"ok": git_ok, "version" if git_ok else "error": git_output.strip().splitlines()[0] if git_output.strip() else ""}
    codex = shutil.which("codex")
    codex_ok, codex_output = _probe([codex, "--version"]) if codex else (False, "Executable not found")
    checks["codex"] = {"ok": codex_ok, "version" if codex_ok else "error": codex_output.strip().splitlines()[0] if codex_output.strip() else ""}
    required_flags = ("--ignore-user-config", "--json", "--output-last-message", "--sandbox")
    if codex:
        help_ok, help_output = _probe([codex, "exec", "--help"])
        missing = [flag for flag in required_flags if flag not in help_output]
        checks["codex_exec"] = {"ok": help_ok and not missing, "missing_flags": missing}
        if not help_ok:
            checks["codex_exec"]["error"] = help_output
    else:
        checks["codex_exec"] = {"ok": False, "missing_flags": list(required_flags)}
    return {"ok": all(check["ok"] for check in checks.values()), "checks": checks}


def _emit(value) -> None:
    # ASCII escaping keeps error messages JSON-safe even for an invalid input
    # containing escaped lone surrogates in unknown field names.
    print(json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")))


def _error(error: Exception, code: int) -> int:
    message = str(error.args[0]) if isinstance(error, KeyError) and error.args else str(error)
    _emit({"error": {"type": type(error).__name__, "message": message}})
    return code


def main(argv: list[str] | None = None) -> int:
    try:
        arguments = _parser().parse_args(argv)
        command = arguments.command
        if command in _MUTATIONS:
            assert_operator()
        if command == "validate":
            definition = load_definition(arguments.workflow)
            _emit({"valid": True, "definition": definition})
            return 0
        if command == "doctor":
            result = doctor()
            _emit(result)
            return 0 if result["ok"] else 1
        if command == "mcp":
            from .mcp import serve
            # Transport shutdown must not leak ordinary CLI JSON into JSON-RPC.
            try:
                return serve(arguments.state_dir)
            except KeyboardInterrupt:
                return 130
            except OSError:
                return 1

        from .storage import Store
        store = Store(arguments.state_dir, global_workers=arguments.global_workers if command == "init" else None)
        if command == "init":
            _emit({"initialized": True, "state_dir": str(store.state_dir), "global_workers": arguments.global_workers})
            return 0
        if command == "status":
            _emit(store.status(arguments.run_id))
            return 0
        if command == "list":
            _emit({"runs": store.list_runs()})
            return 0
        if command == "cancel":
            _emit(store.request_cancel(arguments.run_id))
            return 0

        from .engine import Engine
        engine = Engine(store)
        if command in {"create", "start"}:
            definition = load_definition(arguments.workflow)
            run_id = engine.create(definition, arguments.repo)
            if command == "create":
                _emit(store.status(run_id))
                return 0
        else:
            run_id = arguments.run_id
        if command == "export":
            destination = engine.export(run_id, arguments.output)
            _emit({"run_id": run_id, "patch": str(destination)})
            return 0
        result = engine.run(run_id, resume_cancelled=command == "resume")
        _emit(result)
        return _STATUS_CODES.get(result.get("status"), 1)
    except (ValidationError, ValueError, KeyError) as error:
        return _error(error, 2)
    except KeyboardInterrupt:
        _emit({"error": {"type": "KeyboardInterrupt", "message": "Interrupted"}})
        return 130
    except (OSError, RuntimeError) as error:
        from .storage import LockedRun
        return _error(error, 4 if isinstance(error, LockedRun) else 1)


if __name__ == "__main__":
    raise SystemExit(main())
