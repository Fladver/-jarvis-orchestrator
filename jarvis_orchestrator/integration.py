"""Install the packaged Codex integration without taking over user settings.

Only the ``jarvis`` MCP entry and hash-verified files recorded in our receipt
belong to this installer. Codex owns its config format and performs every config
mutation itself. The rest of the home directory is never copied or inspected.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterable

from .locks import FileLock


SERVER_NAME = "jarvis"
_LIMIT = 256 * 1024
_TIMEOUT = 20.0


class IntegrationError(ValueError):
    """Setup cannot continue without changing something Jarvis does not own."""


def skill_assets() -> dict[str, bytes]:
    """Read packaged assets, including from an installed wheel, not the cwd."""
    root = files("jarvis_orchestrator").joinpath("resources", "codex_skill")
    result: dict[str, bytes] = {}

    def collect(directory, prefix: str = "") -> None:
        for entry in sorted(directory.iterdir(), key=lambda item: item.name):
            relative = prefix + entry.name
            if entry.is_dir():
                collect(entry, relative + "/")
            elif entry.is_file():
                result[relative] = entry.read_bytes()

    collect(root)
    if not result.get("SKILL.md"):
        raise IntegrationError("The installed Jarvis package is missing its Codex skill. Reinstall Jarvis.")
    return result


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _atomic_write(path: Path, value: bytes) -> None:
    for parent in path.parents:
        if parent.is_symlink():
            raise IntegrationError(f"Refusing to write through a symbolic link: {parent}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise IntegrationError(f"Refusing to replace a symbolic link: {path}")
    fd, temporary = tempfile.mkstemp(prefix=".jarvis-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _json_write(path: Path, value: dict) -> None:
    _atomic_write(path, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _paths(state_dir, home, codex_home):
    explicit_home = home is not None
    user_home = Path(home if explicit_home else Path.home()).expanduser().resolve()
    codex = Path(codex_home or (None if explicit_home else os.environ.get("CODEX_HOME"))
                 or user_home / ".codex").expanduser().resolve()
    state = Path(state_dir).expanduser().resolve()
    skill = user_home / ".agents" / "skills" / SERVER_NAME
    receipt = state / "integrations" / "codex.json"
    return state, user_home, codex, skill, receipt


@contextmanager
def _installation_lock(receipt: Path):
    receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = FileLock(receipt.with_suffix(".lock"))
    try:
        try:
            lock.acquire()
        except BlockingIOError as error:
            raise IntegrationError("Another Jarvis setup is running. Wait for it to finish.") from error
        yield
    finally:
        lock.release()


def _read_manifest(receipt: Path, home: Path, codex_home: Path, skill: Path) -> dict | None:
    if receipt.is_symlink():
        raise IntegrationError(f"Invalid Jarvis installation receipt: {receipt}")
    if not receipt.exists():
        return None
    if receipt.stat().st_size > _LIMIT:
        raise IntegrationError(f"Invalid Jarvis installation receipt: {receipt}")
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != 1
                or data.get("home") != str(home) or data.get("codex_home") != str(codex_home)
                or data.get("skill_path") != str(skill) or not isinstance(data.get("files"), dict)):
            raise ValueError("wrong installation context")
        if not data["files"] or "SKILL.md" not in data["files"] or not isinstance(data.get("server"), dict):
            raise ValueError("incomplete installation receipt")
        for relative, digest in data["files"].items():
            parsed = PurePosixPath(relative)
            if (not relative or parsed.is_absolute() or ".." in parsed.parts or "\\" in relative
                    or ":" in relative or str(parsed) != relative
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(character not in "0123456789abcdef" for character in digest)):
                raise ValueError("invalid owned file")
        return data
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise IntegrationError(f"Cannot verify Jarvis ownership from {receipt}; no user files were changed.") from error


def _command(codex_command: str | Iterable[str] | None) -> list[str]:
    arguments = [codex_command] if isinstance(codex_command, str) else list(codex_command or ["codex"])
    if not arguments or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in arguments):
        raise IntegrationError("Codex command must be a nonempty command and argument list.")
    executable = shutil.which(arguments[0])
    if not executable:
        raise IntegrationError("Codex was not found. Install the Codex CLI, then run jarvis setup again.")
    arguments[0] = os.path.abspath(executable)
    return arguments


def _run(command: list[str], home: Path, codex_home: Path, *arguments: str) -> tuple[int, str, str]:
    """Bound both pipes and runtime; no shell and no persistent command logs."""
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(codex_home))
    argv = [*command, *arguments]
    if os.name == "nt":
        from .process import ProcessError
        from .windows_process import _resolve_argv
        try:
            argv = _resolve_argv(argv, environment, home)
        except (OSError, ProcessError) as error:
            raise IntegrationError(str(error)) from error
    output = [bytearray(), bytearray()]
    excessive = threading.Event()
    try:
        child = subprocess.Popen(argv, cwd=home, env=environment,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as error:
        raise IntegrationError("Could not start Codex. Check that codex --version works, then retry setup.") from error

    def consume(stream, index):
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                remaining = _LIMIT - len(output[index])
                output[index].extend(chunk[:remaining])
                if len(chunk) > remaining:
                    excessive.set()
        finally:
            stream.close()

    readers = [threading.Thread(target=consume, args=(child.stdout, 0), daemon=True),
               threading.Thread(target=consume, args=(child.stderr, 1), daemon=True)]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + _TIMEOUT
    failure = None
    while child.poll() is None:
        if excessive.is_set() or time.monotonic() >= deadline:
            failure = "Codex setup produced too much output." if excessive.is_set() else "Codex setup timed out."
            child.kill()
            break
        time.sleep(0.02)
    child.wait(timeout=5)
    for reader in readers:
        reader.join(timeout=1)
    if failure or excessive.is_set() or any(reader.is_alive() for reader in readers):
        raise IntegrationError(failure or "Codex setup did not finish reading its result.")
    return child.returncode, *(value.decode("utf-8", errors="replace") for value in output)


def _get_server(command, home, codex_home) -> dict | None:
    code, stdout, stderr = _run(command, home, codex_home, "mcp", "get", SERVER_NAME, "--json")
    if code:
        if f"No MCP server named '{SERVER_NAME}' found" in stderr:
            return None
        # Config errors can contain sensitive values. Give a diagnostic command
        # without echoing another tool's unrestricted output into our result.
        raise IntegrationError("Codex could not read its MCP configuration. Run codex mcp get jarvis --json to diagnose it.")
    try:
        value = json.loads(stdout)
        if not isinstance(value, dict) or value.get("name") != SERVER_NAME or not isinstance(value.get("transport"), dict):
            raise ValueError("unexpected server configuration")
        return value
    except (ValueError, RecursionError) as error:
        raise IntegrationError("Codex returned an unsupported MCP configuration. Update the Codex CLI and retry.") from error


def _matches_spec(server: dict | None, specification: dict) -> bool:
    if not server or server.get("enabled", True) is not True:
        return False
    transport = server.get("transport", {})
    return (transport.get("type") == "stdio" and transport.get("command") == specification["command"]
            and transport.get("args", []) == specification["args"]
            and not transport.get("env") and not transport.get("env_vars") and not transport.get("cwd"))


def _set_server(command, home, codex_home, specification: dict | None) -> dict | None:
    arguments = (["mcp", "remove", SERVER_NAME] if specification is None else
                 ["mcp", "add", SERVER_NAME, "--", specification["command"], *specification["args"]])
    code, _, _ = _run(command, home, codex_home, *arguments)
    if code:
        raise IntegrationError("Codex could not update the Jarvis connection. Your run history is unchanged; retry jarvis setup.")
    current = _get_server(command, home, codex_home)
    if (specification is None and current is not None) or (specification is not None and not _matches_spec(current, specification)):
        raise IntegrationError("Codex did not save the expected Jarvis connection. Run jarvis setup again.")
    return current


def _file_bytes(skill: Path, relative: str) -> bytes | None:
    path = skill.joinpath(*PurePosixPath(relative).parts)
    for part in path.parents:
        if part.is_symlink():
            raise IntegrationError(f"Jarvis will not modify files through a symbolic link: {part}")
    if path.is_symlink():
        raise IntegrationError(f"Jarvis will not modify a symbolic link: {path}")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > _LIMIT:
        raise IntegrationError(f"Jarvis skill file is no longer an owned regular file: {path}")
    return path.read_bytes()


def _conflicts(manifest: dict | None, skill: Path, server: dict | None, assets: dict[str, bytes] | None = None) -> list[str]:
    problems: list[str] = []
    if manifest is None:
        if skill.exists() or skill.is_symlink():
            problems.append(f"An existing skill at {skill} is not owned by Jarvis; move it or choose a different home before setup.")
        if server is not None:
            problems.append("The existing Codex MCP entry 'jarvis' is not owned by this installation; rename or remove it yourself before setup.")
        return problems
    expected = manifest.get("server")
    if server is not None and server != expected:
        problems.append("The Codex MCP entry 'jarvis' was changed outside Jarvis; preserve or restore it before setup/removal.")
    for relative, digest in manifest["files"].items():
        try:
            current = _file_bytes(skill, relative)
            if current is not None and _digest(current) != digest:
                problems.append(f"The Jarvis skill file {relative} was edited; save your changes elsewhere or restore it before setup/removal.")
        except IntegrationError as error:
            problems.append(str(error))
    if assets:
        for relative in assets.keys() - manifest["files"].keys():
            try:
                if _file_bytes(skill, relative) is not None:
                    problems.append(f"The new skill file {relative} would replace an unowned file; move it before setup.")
            except IntegrationError as error:
                problems.append(str(error))
    return problems


def installation_status(state_dir, *, home=None, codex_home=None, python_executable=None, codex_command=None) -> dict:
    """Read connection state without creating state directories or touching auth."""
    state, user_home, codex, skill, receipt = _paths(state_dir, home, codex_home)
    result = {"connected": False, "installed": False, "server_name": SERVER_NAME,
              "skill_path": str(skill), "codex_home": str(codex), "manifest_path": str(receipt), "problems": []}
    try:
        manifest = _read_manifest(receipt, user_home, codex, skill)
        result["installed"] = manifest is not None
        server = _get_server(_command(codex_command), user_home, codex)
        result["problems"] = _conflicts(manifest, skill, server)
        if manifest:
            missing = [name for name in manifest["files"] if _file_bytes(skill, name) is None]
            if missing:
                result["problems"].append("Some packaged skill files are missing. Run jarvis setup to restore them.")
            if server is None:
                result["problems"].append("The Codex connection is missing. Run jarvis setup to restore it.")
            result["connected"] = not result["problems"] and manifest.get("phase") == "ready"
        elif not result["problems"]:
            result["problems"].append("Jarvis is not connected to Codex yet. Run jarvis setup.")
    except (IntegrationError, OSError) as error:
        result["problems"].append(str(error))
    return result


def connect_codex(state_dir, *, home=None, codex_home=None, python_executable=None, codex_command=None) -> dict:
    """Install/update the skill and MCP entry, preserving unowned modifications.

    ``home`` and ``codex_home`` are explicit isolation seams for tests and
    portable installations. Never resolve the Python symlink: venv Python must
    keep its venv identity when Codex starts it from an unrelated directory.
    """
    state, user_home, codex, skill, receipt = _paths(state_dir, home, codex_home)
    command = _command(codex_command)
    python = os.path.abspath(os.path.expanduser(str(python_executable or sys.executable)))
    if not Path(python).is_file():
        raise IntegrationError("The installed Python executable is missing. Reinstall Jarvis.")
    assets = skill_assets()
    specification = {"command": python, "args": ["-m", "jarvis_orchestrator", "--state-dir", str(state), "mcp"]}
    with _installation_lock(receipt):
        manifest = _read_manifest(receipt, user_home, codex, skill)
        server = _get_server(command, user_home, codex)
        problems = _conflicts(manifest, skill, server, assets)
        if problems:
            raise IntegrationError(" ".join(problems))
        snapshots = {name: _file_bytes(skill, name) for name in set(assets) | set((manifest or {}).get("files", {}))}
        if manifest and any(value is not None and _digest(value) != manifest["files"].get(name)
                            for name, value in snapshots.items() if name in manifest["files"]):
            raise IntegrationError("The installed skill changed during setup. Your edits were preserved; retry when editing is finished.")
        hashes = {name: _digest(value) for name, value in assets.items()}
        changed = (manifest is None or manifest.get("files") != hashes or not _matches_spec(server, specification)
                   or any(snapshots[name] is None for name in assets) or manifest.get("phase") != "ready")
        if changed:
            old_receipt = receipt.read_bytes() if receipt.exists() else None
            try:
                for name, value in assets.items():
                    if snapshots[name] != value:
                        _atomic_write(skill.joinpath(*PurePosixPath(name).parts), value)
                for name in set(snapshots) - set(assets):
                    if snapshots[name] is not None:
                        skill.joinpath(*PurePosixPath(name).parts).unlink()
                installed_server = server if _matches_spec(server, specification) else _set_server(command, user_home, codex, specification)
                _json_write(receipt, {"version": 1, "phase": "ready", "home": str(user_home),
                                     "codex_home": str(codex), "skill_path": str(skill),
                                     "files": hashes, "server": installed_server})
            except BaseException as failure:
                # Roll back only the files just written and a server still
                # matching our attempted registration; leave concurrent edits.
                rollback_errors = []
                for name, previous in snapshots.items():
                    try:
                        current = _file_bytes(skill, name)
                        written = assets.get(name)
                        if current == written or (name not in assets and current is None):
                            target = skill.joinpath(*PurePosixPath(name).parts)
                            if previous is None:
                                target.unlink(missing_ok=True)
                            else:
                                _atomic_write(target, previous)
                    except (OSError, IntegrationError) as error:
                        rollback_errors.append(str(error))
                try:
                    current_server = _get_server(command, user_home, codex)
                    if current_server != server and _matches_spec(current_server, specification):
                        prior = server.get("transport") if server else None
                        _set_server(command, user_home, codex, prior)
                    if old_receipt is None:
                        receipt.unlink(missing_ok=True)
                    else:
                        _atomic_write(receipt, old_receipt)
                    if manifest is None and skill.exists():
                        _remove_empty_directories(skill)
                except (OSError, IntegrationError) as error:
                    rollback_errors.append(str(error))
                if rollback_errors:
                    raise IntegrationError("Setup failed and could not fully restore the connection. Existing run history is safe. "
                                           "Check codex mcp get jarvis --json and the skill directory before retrying.") from failure
                raise
    result = installation_status(state, home=user_home, codex_home=codex, codex_command=command)
    result.update(changed=changed, restart_required=changed)
    return result


def _remove_empty_directories(skill: Path) -> None:
    for directory in sorted((path for path in skill.rglob("*") if path.is_dir() and not path.is_symlink()),
                            key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    try:
        skill.rmdir()
    except OSError:
        pass


def disconnect_codex(state_dir, *, home=None, codex_home=None, python_executable=None, codex_command=None) -> dict:
    """Remove only verified installed integration files, retaining all runs."""
    state, user_home, codex, skill, receipt = _paths(state_dir, home, codex_home)
    command = _command(codex_command)
    removed: list[str] = []
    preserved: list[str] = []
    with _installation_lock(receipt):
        manifest = _read_manifest(receipt, user_home, codex, skill)
        server = _get_server(command, user_home, codex)
        if manifest is None:
            if skill.exists():
                preserved.append(str(skill))
            if server:
                preserved.append("Codex MCP entry 'jarvis' (unowned)")
            return {"connected": False, "removed": removed, "preserved": preserved, "state_dir": str(state)}
        problems = _conflicts(manifest, skill, server)
        if problems:
            raise IntegrationError(" ".join(problems))
        if server is not None:
            _set_server(command, user_home, codex, None)
            removed.append("Codex MCP entry 'jarvis'")
        for name in manifest["files"]:
            target = skill.joinpath(*PurePosixPath(name).parts)
            if target.exists():
                current = _file_bytes(skill, name)
                if current is not None and _digest(current) == manifest["files"][name]:
                    target.unlink()
                    removed.append(str(target))
                else:
                    preserved.append(str(target))
        if skill.exists():
            _remove_empty_directories(skill)
            if skill.exists():
                preserved.append(str(skill))
        receipt.unlink()
    return {"connected": False, "removed": removed, "preserved": preserved, "state_dir": str(state)}
