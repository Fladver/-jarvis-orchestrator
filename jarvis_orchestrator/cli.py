"""JSON command-line interface for explicitly registered workflows."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading

from . import __version__
from .models import ValidationError, normalize_definition


MAX_DEFINITION_BYTES = 1_048_576
MAX_PROBE_OUTPUT_BYTES = 100_000
_MUTATIONS = frozenset({"init", "create", "start", "run", "resume", "cancel", "export",
                        "setup", "plan", "ask", "execute", "apply", "disconnect", "update", "uninstall", "dashboard", "benchmark-prepare"})
_STATUS_CODES = {"accepted": 0, "failed": 1, "blocked": 2, "exhausted": 3, "cancelled": 130}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValidationError(message)


def default_state_dir() -> Path:
    configured = os.environ.get("JARVIS_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local')) / 'JarvisOrchestrator' / 'state'
    return Path.home() / ".local" / "state" / "jarvis-orchestrator"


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
    validate = commands.add_parser("validate", help="Validate a workflow and warn about common destructive commands")
    validate.add_argument("workflow", type=Path)
    validate.add_argument("--strict-warnings", action="store_true", help="Exit 3 for destructive-command warnings (still does not prove safety)")
    for name in ("create", "start"):
        command = commands.add_parser(name, help="Register a workflow" if name == "create" else "Register and execute a workflow")
        command.add_argument("workflow", type=Path)
        command.add_argument("--repo", type=Path, required=True)
    for name in ("run", "resume", "status", "cancel"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
        if name in {"run", "resume"}:
            command.add_argument("--summary", action="store_true",
                                 help="Emit a bounded run summary; use status for complete evidence")
    commands.add_parser("list", help="List registered runs")
    command = commands.add_parser("export", help="Export the integration diff as a patch")
    command.add_argument("run_id")
    command.add_argument("--output", required=True, type=Path)
    command = commands.add_parser("init", help="Initialize state and configure the global worker limit")
    command.add_argument("--global-workers", type=int, default=2)
    commands.add_parser("doctor", help="Check installed tools without authenticating or invoking a model")
    commands.add_parser("mcp", help="Serve MCP over newline-delimited JSON-RPC on stdio")
    from .commands import add_commands
    add_commands(commands)
    return parser


def _probe(argv: list[str]) -> tuple[bool, str]:
    # Use the same managed process group as workers: a broken version/help
    # executable must not allocate unlimited memory or leave descendants.
    from .process import run_process
    try:
        with tempfile.TemporaryDirectory(prefix="jarvis-doctor-") as directory:
            result = run_process(argv, cwd=Path.cwd(), env=dict(os.environ), log_dir=directory,
                                 timeout=10, max_output_bytes=MAX_PROBE_OUTPUT_BYTES)
            with (Path(directory) / "stdout.log").open("rb") as output:
                text = output.read(MAX_PROBE_OUTPUT_BYTES).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return False, "Executable not found"
    except (OSError, RuntimeError):
        return False, "Could not execute version/help probe"
    if result.output_limit:
        return False, "Version/help probe exceeded the output limit"
    if result.timed_out:
        return False, "Version/help probe timed out"
    if result.returncode != 0:
        return False, f"Version/help probe exited with code {result.returncode}"
    return True, text


def doctor() -> dict:
    """Only inspect tool versions/help; never read credentials or run a model."""
    supported = sys.platform.startswith('linux') or os.name == 'nt' or sys.platform == 'darwin'
    checks = {
        "python": {"ok": sys.version_info >= (3, 11), "version": platform.python_version()},
        "platform": {"ok": supported, "name": platform.system(), 'experimental': sys.platform == 'darwin'},
    }
    if sys.platform == 'darwin':
        import importlib.util
        checks['psutil'] = {'ok': importlib.util.find_spec('psutil') is not None,
                            'purpose': 'Experimental macOS process identity; install jarvis-orchestrator[macos]'}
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
    try:
        print(json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")), flush=True)
    except OSError as error:
        # The Windows CRT can report a disconnected pipe as EINVAL (CPython
        # bpo-35754). Normalize only this output operation, never file errors.
        if os.name == "nt" and error.errno == errno.EINVAL:
            raise BrokenPipeError(errno.EPIPE, "Output reader disconnected") from error
        raise


def _error(error: Exception, code: int) -> int:
    message = str(error.args[0]) if isinstance(error, KeyError) and error.args else str(error)
    _emit({"error": {"type": type(error).__name__, "message": message}})
    return code


@contextmanager
def _termination_interrupt():
    """Give SIGTERM the same durable cancellation path as a single Ctrl-C."""
    # An embedded call from another thread cannot own process signal handlers.
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, _frame):
        # Repeated service-stop signals must not interrupt child cleanup.
        signal.signal(signum, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _run_summary(result):
    value = {key: result.get(key) for key in ("id", "status", "attempt_count", "usage")}
    if result.get("error"):
        value["error"] = str(result["error"])[:4000]
    return value


def _main(argv: list[str] | None = None) -> int:
    store = None
    execution_run_id = None
    try:
        if not (sys.argv[1:] if argv is None else argv):
            from .commands import welcome
            welcome()
            return 0
        arguments = _parser().parse_args(argv)
        command = arguments.command
        if command in _MUTATIONS:
            assert_operator()
        if command == "validate":
            from .safety import workflow_warnings
            definition = load_definition(arguments.workflow)
            warnings = workflow_warnings(definition)
            _emit({"valid": True, "definition": definition, 'warnings': warnings,
                   'safety_note': 'Structural validation and warnings do not establish command safety.'})
            return 3 if arguments.strict_warnings and any(w['severity'] == 'warning' for w in warnings) else 0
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
            except BrokenPipeError:
                # The outer entry point silences the buffered stdout before
                # interpreter shutdown; never emit CLI JSON onto MCP stdout.
                raise
            except OSError:
                return 1

        from .commands import PRODUCT_COMMANDS, handle
        if command in PRODUCT_COMMANDS:
            return handle(arguments)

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
        execution_run_id = run_id
        with _termination_interrupt():
            result = engine.run(run_id, resume_cancelled=command == "resume")
        _emit(_run_summary(result) if getattr(arguments, "summary", False) else result)
        return _STATUS_CODES.get(result.get("status"), 1)
    except (ValidationError, ValueError, KeyError) as error:
        return _error(error, 2)
    except KeyboardInterrupt:
        value = {"error": {"type": "KeyboardInterrupt", "message": "Interrupted"}}
        if store is not None and execution_run_id is not None:
            try:
                run = store.get_run(execution_run_id)
                if run["status"] != "accepted":
                    run = store.request_cancel(execution_run_id)
                    value["cancellation_requested"] = True
                    value["recovery_required"] = run["status"] == "running"
                value["run"] = _run_summary(run)
            except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
                value["cancellation_error"] = {"type": type(error).__name__, "message": str(error)}
        _emit(value)
        return 130
    except BrokenPipeError:
        raise
    except (OSError, RuntimeError, sqlite3.Error) as error:
        from .storage import LockedRun
        return _error(error, 4 if isinstance(error, LockedRun) else 1)


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except BrokenPipeError:
        # No JSON response can reach a closed reader. Redirect before Python's
        # final flush so it does not print a second, misleading traceback.
        try:
            descriptor = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(descriptor, sys.stdout.fileno())
            finally:
                os.close(descriptor)
        except (OSError, AttributeError, ValueError):
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
