"""Shared standard-library installer used by the POSIX and Windows launchers.

It is also executable from a downloaded, revision-pinned source checkout. Venvs
are never moved after creation: their entry points contain absolute paths.
Updates retain older runtimes so existing Codex sessions can finish safely.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
import venv

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from jarvis_orchestrator.integration import (  # noqa: E402
    IntegrationError, _atomic_write, _installation_lock, _json_write, disconnect_codex,
)


DEFAULT_REVISION = "v0.2.0"
REPOSITORY = "https://github.com/Fladver/-jarvis-orchestrator.git"


def validate_revision(revision: str) -> str:
    if not isinstance(revision, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", revision):
        raise IntegrationError("Choose a version tag such as v0.2.0 or a full commit hash; moving branch names are not installation revisions.")
    return revision


def default_install_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "JarvisOrchestrator"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "jarvis-orchestrator"


def default_bin_dir(install_dir: Path) -> Path:
    return install_dir / "bin" if os.name == "nt" else Path.home() / ".local" / "bin"


def _hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _read_receipt(path: Path, install_dir: Path) -> dict | None:
    if path.is_symlink():
        raise IntegrationError("Jarvis will not replace an installation receipt symbolic link.")
    if not path.exists():
        return None
    try:
        if path.stat().st_size > 256 * 1024:
            raise ValueError("invalid receipt")
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or value.get("version") != 1
                or value.get("install_dir") != str(install_dir)
                or not isinstance(value.get("launchers"), dict)):
            raise ValueError("invalid receipt")
        return value
    except (OSError, ValueError, TypeError) as error:
        raise IntegrationError("Cannot verify the previous installation. Preserve installation.json before repairing Jarvis.") from error


def _check_owned_launchers(receipt: dict | None, destinations: list[Path]) -> None:
    owned = (receipt or {}).get("launchers", {})
    for path in destinations:
        if path.is_symlink():
            raise IntegrationError(f"Jarvis will not replace a launcher symbolic link: {path}")
        if path.exists():
            if not path.is_file() or path.stat().st_size > 65536 or _hash(path.read_bytes()) != owned.get(str(path)):
                raise IntegrationError(f"An existing or edited launcher is preserved at {path}. Move it before installing Jarvis.")


def _run(arguments: list[str], *, cwd: Path | None = None) -> None:
    # Do not let a source checkout on PYTHONPATH conceal a broken installed wheel.
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    subprocess.run(arguments, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                   check=True, timeout=600)


def _launchers(python: Path, bin_dir: Path, state_dir: Path | None = None) -> dict[Path, bytes]:
    # Keep installation state as a per-process default. An existing environment
    # value and the CLI's explicit --state-dir retain their normal precedence.
    if os.name == "nt":
        # Batch expansion has two independent special characters; quote the
        # executable and double percent signs in literal installation paths.
        escaped = str(python).replace("%", "%%")
        if any(character in escaped for character in '\r\n"'):
            raise IntegrationError("The installation path contains characters unsupported by a Windows launcher.")
        state_default = ""
        if state_dir is not None:
            escaped_state = str(state_dir).replace("%", "%%")
            if any(character in escaped_state for character in '\r\n"'):
                raise IntegrationError("The state path contains characters unsupported by a Windows launcher.")
            state_default = f'if not defined JARVIS_STATE_DIR set "JARVIS_STATE_DIR={escaped_state}"\r\n'
        return {bin_dir / "jarvis.cmd":
                (f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n{state_default}"{escaped}" -m jarvis_orchestrator %*\r\n').encode("utf-8")}
    state_default = ""
    if state_dir is not None:
        state_default = ('if [ -z "${JARVIS_STATE_DIR:-}" ]; then\n'
                         '    export JARVIS_STATE_DIR=' + shlex.quote(str(state_dir)) + '\nfi\n')
    return {bin_dir / "jarvis":
            ("#!/bin/sh\n" + state_default + "exec " + shlex.quote(str(python)) + ' -m jarvis_orchestrator "$@"\n').encode("utf-8")}


def _add_windows_path(bin_dir: Path) -> bool:
    if os.name != "nt":
        return False
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            previous, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            previous, kind = "", winreg.REG_EXPAND_SZ
        if not isinstance(previous, str):
            raise IntegrationError("The Windows user PATH is not text. The installed launcher is available by its full path.")
        parts = previous.split(";")
        normalized = os.path.normcase(os.path.normpath(str(bin_dir)))
        if any(os.path.normcase(os.path.normpath(part.strip('"'))) == normalized for part in parts if part):
            return False
        winreg.SetValueEx(key, "Path", 0, kind, previous.rstrip(";") + (";" if previous else "") + str(bin_dir))
    return True


def _remove_windows_path(bin_dir: Path) -> None:
    if os.name != "nt":
        return
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            previous, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return
        if not isinstance(previous, str):
            raise IntegrationError("The Windows user PATH changed format; its Jarvis entry was preserved.")
        normalized = os.path.normcase(os.path.normpath(str(bin_dir)))
        parts = [part for part in previous.split(";")
                 if not part or os.path.normcase(os.path.normpath(part.strip('"'))) != normalized]
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts))


def _installed_directory(install_dir=None) -> Path:
    if install_dir is not None:
        return Path(install_dir).expanduser().resolve()
    # A custom installation can find its receipt from its venv executable.
    # Resolving the executable symlink here would lose that relationship.
    executable = Path(os.path.abspath(sys.executable))
    for candidate in list(executable.parents)[:4]:
        if (candidate / "installation.json").exists():
            return candidate.resolve()
    return default_install_dir().resolve()


def install(source, *, revision: str, install_dir=None, bin_dir=None, state_dir=None, no_connect=False, wheel=None) -> dict:
    """Install from an explicit source snapshot; wheel is the offline test seam."""
    source = Path(source).resolve()
    destination = Path(install_dir or default_install_dir()).expanduser().resolve()
    binaries = Path(bin_dir or default_bin_dir(destination)).expanduser().resolve()
    receipt_path = destination / "installation.json"
    if sys.version_info < (3, 11):
        raise IntegrationError("Jarvis needs Python 3.11 or newer. Install Python, then rerun this installer.")
    if not (source / "pyproject.toml").is_file() or not (source / "jarvis_orchestrator" / "__init__.py").is_file():
        raise IntegrationError("The selected source is not a Jarvis Orchestrator checkout.")
    if not no_connect and shutil.which("codex") is None:
        raise IntegrationError("Install the Codex CLI first, then rerun this installer. Existing files have not been replaced.")
    validate_revision(revision)
    with _installation_lock(receipt_path):
        previous = _read_receipt(receipt_path, destination)
        from jarvis_orchestrator.cli import default_state_dir
        selected_state = state_dir if state_dir is not None else (
            os.environ.get("JARVIS_STATE_DIR") or (previous or {}).get("state_dir") or default_state_dir())
        selected_state = Path(selected_state).expanduser().resolve()
        version_id = hashlib.sha256(revision.encode()).hexdigest()[:12] + "-" + uuid.uuid4().hex[:8]
        runtime = destination / "versions" / version_id
        python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        launchers = _launchers(python, binaries, selected_state)
        old_paths = [Path(name) for name in (previous or {}).get("launchers", {})]
        _check_owned_launchers(previous, list(set(launchers) | set(old_paths)))
        previous_contents = {path: path.read_bytes() if path.exists() else None for path in set(launchers) | set(old_paths)}
        connected = False
        connection_attempted = False
        published = False
        added_path = False
        try:
            print("Installing Jarvis…", flush=True)
            venv.EnvBuilder(with_pip=True).create(runtime)
            package = str(Path(wheel).resolve()) if wheel else str(source) + ("[macos]" if sys.platform == "darwin" else "")
            _run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", package], cwd=destination)
            _run([str(python), "-I", "-c", "import jarvis_orchestrator; from jarvis_orchestrator.integration import skill_assets; skill_assets()"],
                 cwd=destination)
            if not no_connect:
                setup = [str(python), "-m", "jarvis_orchestrator", "--state-dir", str(selected_state)]
                connection_attempted = True
                _run([*setup, "setup"], cwd=destination)
                connected = True
            for path, content in launchers.items():
                _atomic_write(path, content)
                if os.name != "nt":
                    path.chmod(0o755)
            for path in old_paths:
                if path not in launchers:
                    path.unlink(missing_ok=True)
            added_path = _add_windows_path(binaries)
            owned_path_entries = list((previous or {}).get("owned_path_entries", []))
            if added_path and str(binaries) not in owned_path_entries:
                owned_path_entries.append(str(binaries))
            receipt = {"version": 1, "install_dir": str(destination), "revision": revision,
                       "python": str(python), "launchers": {str(path): _hash(value) for path, value in launchers.items()},
                       "previous_python": (previous or {}).get("python"),
                       "state_dir": str(selected_state),
                       "owned_path_entries": owned_path_entries, "bin_dir": str(binaries)}
            _json_write(receipt_path, receipt)
            published = True
        except BaseException:
            if added_path:
                _remove_windows_path(binaries)
            for path, content in previous_contents.items():
                current = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                if current == launchers.get(path) or (path in old_paths and current is None):
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        _atomic_write(path, content)
                        if os.name != "nt":
                            path.chmod(0o755)
            # A successfully connected runtime may already be used by Codex.
            # Keep it and its precise path for repair; never delete a live venv.
            if not connection_attempted:
                shutil.rmtree(runtime, ignore_errors=True)
            else:
                print(f"Setup may already reference the runtime at {runtime}; it was preserved. Rerun the installer to finish setup.", file=sys.stderr)
            raise
        finally:
            if not published and runtime.exists() and not connection_attempted:
                shutil.rmtree(runtime, ignore_errors=True)
    return {"installed": True, "connected": connected, "revision": revision,
            "python": str(python), "launcher": str(next(iter(launchers))), "install_dir": str(destination)}


def remove_installation(state_dir, *, install_dir=None, home=None, codex_home=None, codex_command=None) -> dict:
    """Disconnect and remove owned command shortcuts; keep history and runtimes.

    An already-running Codex session may have loaded any previous runtime.
    Removing those files would break the session, so they are explicitly
    reported as preserved instead of being silently deleted.
    """
    destination = _installed_directory(install_dir)
    receipt_path = destination / "installation.json"
    with _installation_lock(receipt_path):
        receipt = _read_receipt(receipt_path, destination)
        launchers = [Path(name) for name in (receipt or {}).get("launchers", {})]
        _check_owned_launchers(receipt, launchers)
        result = disconnect_codex(state_dir, home=home, codex_home=codex_home, codex_command=codex_command)
        if receipt:
            for path in launchers:
                if path.exists() and _hash(path.read_bytes()) == receipt["launchers"][str(path)]:
                    path.unlink()
                    result["removed"].append(str(path))
                elif path.exists():
                    result["preserved"].append(str(path))
            for entry in receipt.get("owned_path_entries", []):
                _remove_windows_path(Path(entry))
            receipt_path.unlink()
        result["installed"] = False
        result["install_dir"] = str(destination)
        result["preserved"].append(str(Path(state_dir).expanduser().resolve()))
        versions = destination / "versions"
        if versions.exists():
            result["preserved"].append(str(versions))
        result["message"] = "Jarvis is disconnected and its owned command shortcuts are removed. Saved runs and runtime files are preserved."
        return result


def update_installation(*, revision=DEFAULT_REVISION, install_dir=None, state_dir=None, source=None, no_connect=False) -> dict:
    """Update an installer-managed application to an explicit pinned revision."""
    validate_revision(revision)
    destination = _installed_directory(install_dir)
    receipt = _read_receipt(destination / "installation.json", destination)
    if receipt is None:
        raise IntegrationError("This copy has no installer receipt. Rerun the download installer, or update it with the package manager used to install it.")
    _check_owned_launchers(receipt, [Path(name) for name in receipt["launchers"]])
    if source:
        return install(source, revision=revision, install_dir=destination, bin_dir=receipt["bin_dir"],
                       state_dir=state_dir or receipt.get("state_dir"), no_connect=no_connect)
    git = shutil.which("git")
    if not git:
        raise IntegrationError("Git is required to download this release. Install Git, then retry jarvis update.")
    with tempfile.TemporaryDirectory(prefix="jarvis-update-") as directory:
        checkout = Path(directory) / "source"
        _run([git, "init", "--quiet", str(checkout)])
        _run([git, "-C", str(checkout), "remote", "add", "origin", REPOSITORY])
        _run([git, "-C", str(checkout), "-c", "core.hooksPath=" + os.devnull,
              "fetch", "--quiet", "--depth=1", "origin", revision])
        resolved = subprocess.run([git, "-C", str(checkout), "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                                  text=True, capture_output=True, check=True, timeout=30).stdout.strip()
        validate_revision(resolved)
        _run([git, "-C", str(checkout), "-c", "core.hooksPath=" + os.devnull,
              "checkout", "--quiet", "--detach", resolved])
        # Use the target release's installer so future installer migrations are
        # applied by the release that knows their format.
        arguments = [sys.executable, str(checkout / "jarvis_orchestrator" / "resources" / "installer.py"),
                     "--source", str(checkout), "--revision", resolved, "--install-dir", str(destination),
                     "--bin-dir", receipt["bin_dir"]]
        if no_connect:
            arguments.append("--no-connect")
        selected_state = state_dir or receipt.get("state_dir")
        if selected_state is not None:
            arguments += ["--state-dir", str(Path(selected_state).expanduser().resolve())]
        _run(arguments, cwd=destination)
    current = _read_receipt(destination / "installation.json", destination)
    return {"installed": True, "updated": True, "revision": current["revision"],
            "python": current["python"], "install_dir": str(destination)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Install Jarvis for your current account.")
    parser.add_argument("--source", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--install-dir")
    parser.add_argument("--bin-dir")
    parser.add_argument("--state-dir", help="Keep saved runs and Codex ownership in this explicit directory.")
    parser.add_argument("--no-connect", action="store_true", help="Install the executable; connect later with jarvis setup.")
    arguments = parser.parse_args(argv)
    try:
        result = install(**vars(arguments))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Jarvis installation stopped: {error}", file=sys.stderr)
        return 1
    print("\nJarvis is installed.")
    command = ("& '" + result['launcher'].replace("'", "''") + "'"
               if os.name == "nt" else shlex.quote(result['launcher']))
    if result["connected"]:
        print(f"Jarvis is connected to Codex. In your Git project, run {command} setup once, then open Codex there.")
    else:
        print(f"Connect Codex when ready: {command} setup")
    print(f"Command: {command}")
    if os.name == "nt":
        print("Open a new terminal to use the jarvis command.")
    elif str(Path(result["launcher"]).parent) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"This terminal can use the full command path above; add {Path(result['launcher']).parent} to PATH for jarvis.")
    if sys.platform == "darwin":
        print("macOS support is experimental.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
