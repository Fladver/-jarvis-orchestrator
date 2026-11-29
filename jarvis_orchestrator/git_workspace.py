"""Git snapshots with unique ownership and preservation-first integration.

These helpers never apply changes to the user's source checkout and never
remove worktrees. Every attempt and integration candidate has a fresh UUID.
An adjacent durable record binds a managed checkout to its repository and base.
Git worktrees isolate changes; they are not an operating-system sandbox.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any, Iterator, Mapping
import uuid


class GitError(RuntimeError):
    """An operation could not complete without risking repository data."""


_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_SHA = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_RECORD_NAME = "ownership.json"
_IDENTITY = ["-c", "user.name=Jarvis Orchestrator", "-c", "user.email=jarvis@localhost"]
_WINDOWS = os.name == "nt"
_METADATA_COMMANDS = frozenset({"rev-parse", "merge-base", "symbolic-ref", "ls-tree", "rev-list"})
_INDEX_METADATA_ARGUMENTS = frozenset({
    ("ls-files", "-v", "-z"),
    ("ls-files", "--stage", "-z"),
    ("ls-files", "--unmerged", "-z"),
})


def _environment(*, read_user_config: bool = False) -> dict[str, str]:
    # Inherited GIT_DIR/INDEX_FILE/CONFIG_COUNT must not redirect a worker's Git
    # operation into another repository. No network operation is performed here.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"})
    if not read_user_config:
        env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    return env


def _line_ending_options(cwd: str | Path) -> list[str]:
    """Copy only effective scalar line-ending settings into isolated Git.

    Windows repositories commonly rely on system/global core.autocrlf. Ignoring
    it can make an untouched CRLF checkout appear dirty or change its checkout
    representation. A config-only query cannot run hooks/filters/fsmonitor; the
    actual Git operation still suppresses all ambient executable configuration.
    Repository/worktree settings retain Git's normal precedence.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.fsmonitor=false", "config", "--null",
             "--get-regexp", r"^core\.(autocrlf|eol)$"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_environment(read_user_config=True), timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Cannot inspect Git line-ending settings in {cwd}: {exc}") from exc
    if result.returncode == 1 and not result.stdout:
        return []  # Neither setting is configured: preserve Git's defaults.
    if result.returncode != 0 or len(result.stdout) > 65536:
        raise GitError(f"Cannot inspect bounded Git line-ending settings in {cwd}.")
    values: dict[str, str | None] = {}
    try:
        for entry in result.stdout.split(b"\0"):
            if not entry:
                continue
            key, separator, value = entry.partition(b"\n")
            name = key.decode("ascii").lower()
            if name not in {"core.autocrlf", "core.eol"}:
                raise ValueError("Unexpected setting")
            values[name] = value.decode("ascii").lower() if separator else None
    except (UnicodeError, ValueError) as exc:
        raise GitError("Invalid Git line-ending configuration response.") from exc
    options: list[str] = []
    for name, value in values.items():
        if name == "core.autocrlf":
            if value is None or value in {"true", "yes", "on"}:
                value = "true"
            elif value in {"", "false", "no", "off"}:
                value = "false"
            elif re.fullmatch(r"[+-]?[0-9]{1,10}", value):
                value = "true" if int(value) else "false"
            elif value != "input":
                raise GitError("Unsupported Git core.autocrlf setting.")
        elif value not in {"lf", "crlf", "native"}:
            raise GitError("Unsupported Git core.eol setting.")
        options.extend(["-c", f"{name}={value}"])
    return options


def _argv(cwd: str | Path, args: list[str]) -> list[str]:
    # Enable Git for Windows' long *file* paths for this command and its Git
    # children without modifying the user's local or global configuration.
    # Git's separate GIT_DIR length guard still requires a compact worktree
    # root; core.longpaths alone does not fix the old nested workspace layout.
    platform_options = ["-c", "core.longpaths=true"] if _WINDOWS else []
    # These exact metadata inspections never convert working-tree contents.
    # Avoid a second Git process for each ownership/HEAD/index query. Every
    # conversion-capable or unknown command (including option-prefixed calls
    # and config itself) still reads fresh settings: there is no config cache.
    metadata_only = (bool(args) and args[0] in _METADATA_COMMANDS
                     or tuple(args) in _INDEX_METADATA_ARGUMENTS)
    line_endings = [] if metadata_only else _line_ending_options(cwd)
    return ["git", "-C", str(cwd), "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
            "-c", "tag.gpgSign=false", *platform_options, *line_endings, *_IDENTITY, *args]


def _git(cwd: str | Path, args: list[str], *, check: bool = True,
         stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(_argv(cwd, args), input=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=_environment(), timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Cannot run Git in {cwd}: {exc}") from exc
    if check and result.returncode:
        diagnostic = result.stderr.decode("utf-8", "replace").strip()[-4000:]
        raise GitError(f"Git {' '.join(args[:3])} failed in {cwd}: {diagnostic}")
    return result


def _text(cwd: str | Path, args: list[str]) -> str:
    # rev-parse also returns filesystem paths, whose spaces/tabs/newlines are
    # significant. Remove only Git's one output terminator.
    return _git(cwd, args).stdout.decode("utf-8", "surrogateescape").removesuffix("\n")


def _path(value: str | Path | Mapping[str, Any]) -> Path:
    if isinstance(value, Mapping):
        value = value.get("root") or value.get("path")
    if not isinstance(value, (str, os.PathLike)):
        raise GitError("Repository must be a path or a repository descriptor.")
    return Path(value).expanduser().resolve()


def _component(value: str, label: str) -> str:
    if not isinstance(value, str) or not _COMPONENT.fullmatch(value):
        raise GitError(f"Unsafe {label}: use 1–128 letters, digits, underscores or hyphens.")
    return value


def _commit(repo: str | Path, value: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise GitError("An exact full commit SHA is required, not an arbitrary Git ref.")
    return _text(repo, ["rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"])


def current_head(path: str | Path | Mapping[str, Any]) -> str:
    """Return the current committed HEAD; unborn repositories are rejected."""
    return _text(_path(path), ["rev-parse", "--verify", "HEAD^{commit}"])


def _assert_observable_index(path: Path) -> None:
    # status/add intentionally trust these flags and can miss changed bytes.
    # Refuse rather than silently change the operator's index or claim a full
    # snapshot of a sparse checkout whose files were never inspected.
    for entry in _git(path, ["ls-files", "-v", "-z"]).stdout.split(b"\0"):
        if entry and (entry[:1] == b"S" or entry[:1].islower()):
            name = os.fsdecode(entry[2:])
            raise GitError("Cannot verify or snapshot index entries marked assume-unchanged "
                           f"or skip-worktree; files and index are preserved: {name!r}")


def assert_clean(path: str | Path | Mapping[str, Any]) -> None:
    """Reject changed files, dirty submodules and index flags hiding changes."""
    root = _path(path)
    _assert_observable_index(root)
    status = _git(root, ["status", "--porcelain=v1", "--untracked-files=all",
                         "--ignore-submodules=none", "-z"]).stdout
    if status:
        names = status.decode("utf-8", "replace").replace("\0", "; ")[:1000]
        raise GitError(f"Checkout is not clean; changes are preserved in {root}: {names}")
    _check_submodules(root)


def inspect_repository(path: str | Path | Mapping[str, Any], *, clean: bool = True) -> dict[str, str]:
    """Inspect a committed, non-bare repository using its canonical common dir.

    Different checkouts of the same repository share an identity. Independent
    repositories with the same basename do not. Passing a descriptor rechecks
    it rather than trusting stale identity fields.
    """
    candidate = _path(path)
    if _text(candidate, ["rev-parse", "--is-bare-repository"]) != "false":
        raise GitError("A non-bare working repository is required.")
    root = Path(_text(candidate, ["rev-parse", "--show-toplevel"])).resolve()
    common_raw = Path(_text(root, ["rev-parse", "--git-common-dir"]))
    common = (root / common_raw).resolve() if not common_raw.is_absolute() else common_raw.resolve()
    head = current_head(root)
    identity = hashlib.sha256(os.fsencode(common)).hexdigest()
    if isinstance(path, Mapping):
        for key, actual in (("identity", identity), ("common_dir", str(common))):
            if path.get(key) not in (None, actual):
                raise GitError(f"Repository {key} no longer matches its recorded identity.")
    if clean:
        assert_clean(root)
    return {"root": str(root), "common_dir": str(common), "head": head, "identity": identity}


def _atomic_json(destination: Path, record: dict[str, Any]) -> None:
    parent = destination.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.is_symlink():
        raise GitError("Ownership and receipt files must not be symlinks.")
    # The record is outside the worker's checkout and atomically replaced, so
    # ordinary source edits cannot accidentally stage or change ownership.
    fd, temporary = tempfile.mkstemp(prefix=".ownership-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        _sync_directory(parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_record(parent: Path, record: dict[str, Any]) -> None:
    _atomic_json(parent / _RECORD_NAME, record)


def _sync_directory(path: Path) -> None:
    # Windows does not allow os.open() of directories. Files are individually
    # flushed and published with atomic filesystem operations on both systems.
    if os.name == 'nt':
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _load_record(workspace: str | Path) -> tuple[dict[str, Any], dict[str, str]]:
    supplied = Path(workspace).expanduser().absolute()
    path = supplied.resolve()
    if path != supplied:
        raise GitError("Managed workspace paths must not be redirected through symlinks.")
    record_path = path.parent / _RECORD_NAME
    try:
        if record_path.is_symlink() or record_path.stat().st_size > 16384:
            raise GitError("Invalid managed-workspace ownership record.")
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GitError(f"Missing or invalid ownership record for {path}.") from exc
    if not isinstance(record, dict) or record.get("format") != 1 or record.get("path") != str(path):
        raise GitError(f"Workspace identity does not match its ownership record: {path}")
    info = inspect_repository(path, clean=False)
    if info["root"] != str(path) or any(info[key] != record.get(key) for key in ("common_dir", "identity")):
        raise GitError(f"Workspace is attached to a different repository: {path}")
    branch = _git(path, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    actual_branch = branch.stdout.decode("utf-8", "replace").strip() if branch.returncode == 0 else None
    if branch.returncode not in (0, 1) or actual_branch != record.get("branch"):
        raise GitError(f"Managed workspace branch ownership changed: {path}")
    return record, info


def validate_workspace(path: str | Path, *, run_id: str, kind: str,
                       base_sha: str | None = None,
                       attempt_id: str | None = None) -> dict[str, Any]:
    """Revalidate a persisted task/integration identity without changing it.

    The returned ``head`` is read from Git now, not trusted from the ownership
    record. Callers can compare it with their durable expected integration HEAD.
    Dirty files are retained; cleanliness is a separate, explicit check.
    """
    if kind not in {"integration", "task"}:
        raise GitError("Managed validation kind must be integration or task.")
    run_id = _component(run_id, "run id")
    record, info = _load_record(path)
    if record.get("run_id") != run_id or record.get("kind") != kind:
        raise GitError("Managed workspace run or kind does not match the recorded owner.")
    if base_sha is not None and record.get("base_sha") != _commit(info["root"], base_sha):
        raise GitError("Managed workspace base does not match the recorded owner.")
    if attempt_id is not None and record.get("attempt_id") != _component(attempt_id, "attempt id"):
        raise GitError("Managed workspace attempt does not match the recorded owner.")
    return {**record, "head": info["head"]}


def _create(repo: str | Path | Mapping[str, Any], state_dir: str | Path,
            run_id: str, base_sha: str, *, kind: str, task_id: str | None = None,
            attempt_id: str | None = None) -> dict[str, str]:
    info = inspect_repository(repo, clean=False)
    run_id = _component(run_id, "run id")
    base_sha = _commit(info["root"], base_sha)
    if task_id is not None:
        task_id = _component(task_id, "task id")
    if attempt_id is not None:
        attempt_id = _component(attempt_id, "attempt id")
    state = Path(state_dir).expanduser().resolve()
    # A state directory inside source would dirty the original checkout before
    # the first task; it also lets source operations capture runtime records.
    for protected in (Path(info["root"]), Path(info["common_dir"])):
        if state == protected or protected in state.parents:
            raise GitError("State directory must be outside the source checkout and Git directory.")
    token = uuid.uuid4().hex
    label = f"{kind}-{token}" if task_id is None else f"task-{task_id}-{token}"
    # Git for Windows rejects an explicit GIT_DIR over PATH_MAX - 40 even
    # when core.longpaths is enabled. The former full identity/run/task nesting
    # exceeded that limit under an ordinary user profile. A full fresh UUID
    # reserves each Windows directory; ownership still uses the full durable
    # repository/run/task/attempt identities below, never a shortened hash.
    # Persisted paths are validated by their adjacent receipt, so older layouts
    # remain recoverable and are neither moved nor reused.
    parent = (state / "workspaces" / token if _WINDOWS else
              state / "workspaces" / info["identity"] / f"run-{run_id}" / label)
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=False)
    except OSError as exc:
        raise GitError(f"Cannot reserve a fresh workspace directory {parent}: {exc}") from exc
    path = parent / "checkout"
    branch = f"jarvis/run-{run_id[:48]}-{token}" if kind == "integration" else None
    record: dict[str, Any] = {
        "format": 1, "path": str(path), "common_dir": info["common_dir"],
        "identity": info["identity"], "state_dir": str(state), "run_id": run_id,
        "task_id": task_id, "attempt_id": attempt_id, "base_sha": base_sha,
        "kind": kind, "branch": branch, "status": "creating", "created_at": time.time(),
    }
    _write_record(parent, record)
    args = ["worktree", "add", "-b", branch] if branch else ["worktree", "add", "--detach"]
    try:
        _git(info["root"], [*args, str(path), base_sha])
        actual = inspect_repository(path)
        if actual["common_dir"] != info["common_dir"] or actual["head"] != base_sha:
            raise GitError("Git created a workspace with an unexpected repository or base.")
        record["status"] = "ready"
        _write_record(parent, record)
    except Exception:
        # Even a partially created worktree is retained. A subsequent call gets
        # a new UUID rather than resetting or deleting it.
        record["status"] = "creation_failed"
        _write_record(parent, record)
        raise
    result = {"path": str(path), "base_sha": base_sha, "identity": info["identity"]}
    if branch:
        result["branch"] = branch
    return result


def create_integration(repo: str | Path | Mapping[str, Any], state_dir: str | Path,
                       run_id: str, base_sha: str) -> dict[str, str]:
    """Create a unique integration branch without changing the source checkout."""
    inspect_repository(repo)  # Run creation requires a clean source.
    return _create(repo, state_dir, run_id, base_sha, kind="integration")


def create_task_workspace(repo: str | Path | Mapping[str, Any], state_dir: str | Path,
                          run_id: str, task_id: str, attempt_id: str,
                          base_sha: str) -> dict[str, str]:
    """Create a fresh detached worktree; attempts never reuse another task's path."""
    return _create(repo, state_dir, run_id, base_sha, kind="task",
                   task_id=task_id, attempt_id=attempt_id)


def _ensure_ancestor(repo: str | Path, base_sha: str, head_sha: str) -> None:
    result = _git(repo, ["merge-base", "--is-ancestor", base_sha, head_sha], check=False)
    if result.returncode != 0:
        raise GitError("Worker HEAD is not descended from its recorded base; changes are preserved.")


def _is_ancestor(repo: str | Path, older: str, newer: str) -> bool:
    result = _git(repo, ["merge-base", "--is-ancestor", older, newer], check=False)
    if result.returncode not in (0, 1):
        raise GitError("Cannot determine integration ancestry.")
    return result.returncode == 0


def _check_submodules(path: Path) -> None:
    # A superproject patch cannot preserve an uncommitted submodule worktree.
    # Refuse instead of claiming that git add -A captured those nested files.
    for item in _git(path, ["ls-files", "--stage", "-z"]).stdout.split(b"\0"):
        if not item.startswith(b"160000 "):
            continue
        try:
            name = os.fsdecode(item.split(b"\t", 1)[1])
        except IndexError as exc:
            raise GitError("Malformed Git submodule index entry.") from exc
        submodule = path / name
        if submodule.is_symlink():
            raise GitError(f"Submodule path was replaced by a symlink; files preserved: {submodule}")
        if (submodule / ".git").exists():
            # Check nested indexes too: superproject status cannot see a dirty
            # file hidden by assume-unchanged inside an initialized submodule.
            actual_root = Path(_text(submodule, ["rev-parse", "--show-toplevel"])).resolve()
            if actual_root != submodule.resolve():
                raise GitError(f"Submodule checkout is redirected; files preserved: {submodule}")
            try:
                assert_clean(submodule)
            except GitError as exc:
                raise GitError(f"Dirty or unsupported submodule cannot be captured in a "
                               f"superproject patch: {submodule}. {exc}") from exc


def _different(repo: str | Path, base_sha: str, head_sha: str) -> bool:
    result = _git(repo, ["diff", "--quiet", "--no-ext-diff", "--no-textconv",
                         "--ignore-submodules=none", base_sha, head_sha, "--"], check=False)
    if result.returncode not in (0, 1):
        raise GitError("Cannot compare snapshot trees.")
    return result.returncode == 1


def _identical_patch(temporary: str, destination: Path) -> bool:
    """Compare a regular existing artifact without following links or writing it."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(destination, flags)
        with os.fdopen(fd, "rb") as existing, open(temporary, "rb") as incoming:
            before = os.fstat(existing.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != os.fstat(incoming.fileno()).st_size:
                return False
            while True:
                chunk = incoming.read(1024 * 1024)
                if chunk != existing.read(1024 * 1024):
                    return False
                if not chunk:
                    break
            after = os.fstat(existing.fileno())
            live = destination.stat(follow_symlinks=False)
            fields = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
            if any(getattr(before, key) != getattr(after, key) for key in fields):
                return False
            # CPython 3.12 on Windows exposes ChangeTime through fstat but
            # preserves creation time as stat/lstat.st_ctime for compatibility.
            # Compare ctime before/after on the same descriptor, not between
            # those different APIs. File identity and mtime still bind the
            # live non-symlink path; birthtime is compared when available.
            live_fields = fields if not _WINDOWS else fields[:-1]
            if _WINDOWS and hasattr(before, "st_birthtime_ns") and hasattr(live, "st_birthtime_ns"):
                live_fields += ("st_birthtime_ns",)
            return all(getattr(after, key) == getattr(live, key) for key in live_fields)
    except OSError:
        return False


def export_patch(repo_or_workspace: str | Path | Mapping[str, Any], base_sha: str,
                 head_sha: str, destination: str | Path, *, allow_identical: bool = False) -> str:
    """Atomically publish a binary patch without replacing an existing path.

    Internal snapshot retries may reuse a byte-identical regular artifact;
    conflicting contents and symlinks are always preserved and rejected.
    """
    repo = _path(repo_or_workspace)
    base_sha, head_sha = _commit(repo, base_sha), _commit(repo, head_sha)
    destination = Path(destination).expanduser().absolute()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.is_symlink():
        raise GitError("Patch destination must not be a symlink.")
    destination = destination.parent.resolve() / destination.name
    fd, temporary = tempfile.mkstemp(prefix=".patch-", dir=destination.parent)
    args = ["diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
            "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "--no-relative",
            "--ignore-submodules=none", "--submodule=short",
            base_sha, head_sha, "--"]
    try:
        with os.fdopen(fd, "wb") as handle:
            try:
                result = subprocess.run(_argv(repo, args), stdout=handle, stderr=subprocess.PIPE,
                                        env=_environment(), timeout=120)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise GitError(f"Cannot export snapshot patch: {exc}") from exc
            if result.returncode:
                raise GitError(f"Cannot export snapshot patch: {result.stderr.decode('utf-8', 'replace')[-4000:]}")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Both paths are on the same filesystem. link publishes the fully
            # fsynced bytes atomically and fails if any destination already
            # exists, including one created after the caller's preflight check.
            os.link(temporary, destination)
        except FileExistsError as exc:
            if not allow_identical or not _identical_patch(temporary, destination):
                raise GitError(f"Patch destination already exists; preserved without overwrite: {destination}") from exc
        except OSError as exc:
            raise GitError(f"Cannot publish snapshot patch without overwriting: {exc}") from exc
        _sync_directory(destination.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return str(destination)


def snapshot_changes(workspace: str | Path, base_sha: str,
                     artifact_dir: str | Path) -> dict[str, Any]:
    """Commit all non-ignored changes and preserve a full base-to-result patch.

    Already committed worker changes are included too. Dirty submodules and
    changed ownership fail explicitly with the original checkout retained.
    """
    record, info = _load_record(workspace)
    path = Path(info["root"])
    base_sha = _commit(path, base_sha)
    if base_sha != record["base_sha"]:
        raise GitError("Snapshot base does not match this attempt's recorded base.")
    _ensure_ancestor(path, base_sha, info["head"])
    artifacts = Path(artifact_dir).expanduser().resolve()
    if artifacts == path or path in artifacts.parents:
        raise GitError("Snapshot artifacts must be outside the worker checkout.")
    if _git(path, ["ls-files", "--unmerged", "-z"]).stdout:
        raise GitError(f"Unresolved merge index is preserved without staging or committing: {path}")
    _assert_observable_index(path)
    _check_submodules(path)
    _git(path, ["add", "--all", "--", "."])
    staged = _git(path, ["diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
                         "--ignore-submodules=none"], check=False)
    if staged.returncode not in (0, 1):
        raise GitError("Cannot inspect staged worker snapshot.")
    if staged.returncode == 1:
        _git(path, ["commit", "--no-verify", "--no-gpg-sign", "-m", "Jarvis: preserve worker snapshot"])
    head = current_head(path)
    assert_clean(path)
    artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
    patch = export_patch(path, base_sha, head, artifacts / f"changes-{head}.patch", allow_identical=True)
    record.update({"status": "snapshotted", "snapshot_commit": head, "patch": patch})
    _write_record(path.parent, record)
    return {"commit": head, "patch": patch, "changed": _different(path, base_sha, head)}


@contextmanager
def _integration_lock(path: Path) -> Iterator[None]:
    from .locks import FileLock
    lock_path = path.parent / "integration.lock"
    lock = FileLock(lock_path)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                lock.acquire()
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GitError("Integration is owned by another live operation.")
                time.sleep(0.02)
        yield
    finally:
        lock.release()


def integration_contains(integration_path: str | Path, worker_commit: str, *,
                         base_sha: str | None = None) -> bool:
    """Recognize a completed integration after a crash before database update.

    Receipts are written before the branch advances. A receipt is evidence only
    when its exact result commit is present in this integration's ancestry.
    A receipt identifies a base-to-worker delta, not only the worker commit.
    Worker-provided commit message trailers alone are never trusted.
    """
    record, info = _load_record(integration_path)
    if record.get("kind") != "integration":
        raise GitError("Integration receipts belong only to an integration worktree.")
    path = Path(info["root"])
    worker_commit = _commit(path, worker_commit)
    if base_sha is not None:
        base_sha = _commit(path, base_sha)
        _ensure_ancestor(path, base_sha, worker_commit)
    # With a supplied base, raw worker ancestry is not an application receipt:
    # that commit may have arrived through a different delta, followed by an
    # independent revert. Only the literal empty delta needs no receipt.
    if worker_commit == base_sha:
        return True
    if base_sha is None and _is_ancestor(path, worker_commit, info["head"]):
        return True
    receipt = _read_integration_receipt(path, info, worker_commit, base_sha)
    if receipt is None:
        return False
    result_commit = _commit(path, receipt.get("result_commit"))
    return _is_ancestor(path, result_commit, info["head"])


def _read_integration_receipt(path: Path, info: dict[str, str],
                              worker_commit: str, base_sha: str | None = None) -> dict[str, Any] | None:
    directory = path.parent / "receipts"
    legacy_path = directory / f"{worker_commit}.json"
    if base_sha is not None:
        receipt_path = directory / f"{worker_commit}-{base_sha}.json"
        if not receipt_path.exists() and not receipt_path.is_symlink():
            receipt_path = legacy_path
    else:
        matches = list(directory.glob(f"{worker_commit}-*.json"))
        if len(matches) > 1:
            raise GitError("Snapshot base is required: this worker commit has multiple integration deltas.")
        receipt_path = matches[0] if matches else legacy_path
    if not receipt_path.exists() and not receipt_path.is_symlink():
        return None
    try:
        if receipt_path.is_symlink() or receipt_path.stat().st_size > 16384:
            raise GitError("Invalid integration receipt file.")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GitError("Cannot read integration receipt; refusing uncertain recovery.") from exc
    if (not isinstance(receipt, dict) or receipt.get("format") != 1
            or receipt.get("path") != str(path) or receipt.get("identity") != info["identity"]
            or receipt.get("worker_commit") != worker_commit):
        raise GitError("Integration receipt identity mismatch.")
    saved_base = _commit(path, receipt.get("base_sha"))
    if receipt_path != legacy_path and receipt_path.name != f"{worker_commit}-{saved_base}.json":
        raise GitError("Integration receipt base identity mismatch.")
    if base_sha is not None and saved_base != base_sha:
        # Legacy names were keyed only by worker SHA. They prove only their
        # recorded delta; another base must undergo its own integration.
        return None
    return receipt


def integration_result(integration_path: str | Path, worker_commit: str,
                       expected_previous: str | None = None, *,
                       base_sha: str | None = None) -> str | None:
    """Return only the exact recorded integration result for strict recovery.

    Raw ancestry is insufficient: a later external commit must not become an
    accepted recovery result. The receipt must bind the saved previous HEAD to
    the live result HEAD; an unmatched or not-yet-applied receipt returns None.
    """
    record, info = _load_record(integration_path)
    if record.get("kind") != "integration":
        raise GitError("Integration receipts belong only to an integration worktree.")
    path = Path(info["root"])
    worker_commit = _commit(path, worker_commit)
    if base_sha is not None:
        base_sha = _commit(path, base_sha)
        _ensure_ancestor(path, base_sha, worker_commit)
    receipt = _read_integration_receipt(path, info, worker_commit, base_sha)
    if receipt is None:
        return None
    previous = _commit(path, receipt.get("previous_head"))
    result = _commit(path, receipt.get("result_commit"))
    if expected_previous is not None and previous != _commit(path, expected_previous):
        return None
    if info["head"] != result or not _is_ancestor(path, previous, result):
        return None
    return result


def _prepare_receipt(path: Path, info: dict[str, str], worker_commit: str,
                     base_sha: str, result_commit: str,
                     candidate_path: Path | None = None) -> None:
    _atomic_json(path.parent / "receipts" / f"{worker_commit}-{base_sha}.json", {
        "format": 1, "path": str(path), "identity": info["identity"],
        "worker_commit": worker_commit, "base_sha": base_sha,
        "previous_head": info["head"], "result_commit": result_commit,
        "candidate_path": str(candidate_path) if candidate_path else None,
        "created_at": time.time(),
    })


def integrate_commit(integration_path: str | Path, commit: str, base_sha: str) -> str:
    """Integrate the complete worker delta without destructive rollback.

    A divergent delta is first applied and committed in a fresh candidate.
    Conflict leaves that candidate and the worker intact, and never changes the
    integration tree. Successful candidates fast-forward the integration branch.
    """
    path = Path(integration_path).expanduser().absolute()
    record, info = _load_record(path)
    if record.get("kind") != "integration":
        raise GitError("Only an owned integration worktree may accept task snapshots.")
    with _integration_lock(path):
        record, info = _load_record(path)
        assert_clean(path)
        previous = info["head"]
        commit, base_sha = _commit(path, commit), _commit(path, base_sha)
        _ensure_ancestor(path, base_sha, commit)
        # A task may only integrate a delta based on this run's past state.
        _ensure_ancestor(path, base_sha, previous)
        if integration_contains(path, commit, base_sha=base_sha):
            return previous
        if not _different(path, base_sha, commit):
            _prepare_receipt(path, info, commit, base_sha, previous)
            return previous
        target = commit
        candidate_path: Path | None = None
        if previous != base_sha:
            candidate = _create(info, record["state_dir"], record["run_id"], previous, kind="candidate")
            candidate_path = Path(candidate["path"])
            patch = export_patch(path, base_sha, commit, candidate_path.parent / "incoming.patch")
            applied = _git(candidate_path, ["apply", "--index", "--3way", "--whitespace=nowarn", patch], check=False)
            if applied.returncode:
                candidate_record, _ = _load_record(candidate_path)
                candidate_record.update({"status": "conflict", "incoming_commit": commit,
                                         "incoming_base": base_sha, "patch": patch})
                _write_record(candidate_path.parent, candidate_record)
                diagnostic = applied.stderr.decode("utf-8", "replace").strip()[-2000:]
                raise GitError(f"Integration conflict; original integration unchanged at {previous}. "
                               f"Worker and candidate preserved: {candidate_path}. {diagnostic}")
            staged = _git(candidate_path, ["diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
                                           "--ignore-submodules=none"], check=False)
            if staged.returncode not in (0, 1):
                raise GitError(f"Cannot inspect preserved integration candidate {candidate_path}.")
            if staged.returncode == 1:
                _git(candidate_path, ["commit", "--no-verify", "--no-gpg-sign", "-m",
                                      f"Jarvis: integrate worker snapshot {commit[:12]}\n\n"
                                      f"Jarvis-Source-Commit: {commit}\nJarvis-Source-Base: {base_sha}"])
            target = current_head(candidate_path)
            assert_clean(candidate_path)
        # An external edit during candidate construction is not overwritten.
        if current_head(path) != previous:
            raise GitError("Integration HEAD changed concurrently; candidate and worker preserved.")
        assert_clean(path)
        # This durable write comes before the externally visible branch update;
        # recovery checks its commit ancestry rather than a success boolean.
        _prepare_receipt(path, info, commit, base_sha, target, candidate_path)
        _git(path, ["merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", target])
        result = current_head(path)
        if result != target:
            raise GitError("Integration did not reach its expected snapshot; inspect preserved worktrees.")
        assert_clean(path)
        record.update({"status": "integrated", "head": result, "last_worker_commit": commit})
        _write_record(path.parent, record)
        if candidate_path is not None:
            candidate_record, _ = _load_record(candidate_path)
            candidate_record["status"] = "integrated"
            _write_record(candidate_path.parent, candidate_record)
        return result
