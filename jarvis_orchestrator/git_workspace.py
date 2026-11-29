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


def _environment() -> dict[str, str]:
    # Inherited GIT_DIR/INDEX_FILE/CONFIG_COUNT must not redirect a worker's Git
    # operation into another repository. No network operation is performed here.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"})
    return env


def _argv(cwd: str | Path, args: list[str]) -> list[str]:
    return ["git", "-C", str(cwd), "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
            "-c", "tag.gpgSign=false", *_IDENTITY, *args]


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
    return _git(cwd, args).stdout.decode("utf-8", "surrogateescape").strip()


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


def assert_clean(path: str | Path | Mapping[str, Any]) -> None:
    """Reject staged, unstaged, untracked or dirty submodule changes."""
    root = _path(path)
    status = _git(root, ["status", "--porcelain=v1", "--untracked-files=all",
                         "--ignore-submodules=none", "-z"]).stdout
    if status:
        names = status.decode("utf-8", "replace").replace("\0", "; ")[:1000]
        raise GitError(f"Checkout is not clean; changes are preserved in {root}: {names}")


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
        directory = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_record(parent: Path, record: dict[str, Any]) -> None:
    _atomic_json(parent / _RECORD_NAME, record)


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
    parent = state / "workspaces" / info["identity"] / f"run-{run_id}" / label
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
        if (submodule / ".git").exists():
            status = _git(submodule, ["status", "--porcelain=v1", "--untracked-files=all",
                                      "--ignore-submodules=none", "-z"]).stdout
            if status:
                raise GitError(f"Dirty submodule cannot be captured in a superproject patch: {submodule}")


def _different(repo: str | Path, base_sha: str, head_sha: str) -> bool:
    result = _git(repo, ["diff", "--quiet", "--no-ext-diff", "--no-textconv",
                         base_sha, head_sha, "--"], check=False)
    if result.returncode not in (0, 1):
        raise GitError("Cannot compare snapshot trees.")
    return result.returncode == 1


def export_patch(repo_or_workspace: str | Path | Mapping[str, Any], base_sha: str,
                 head_sha: str, destination: str | Path) -> str:
    """Atomically export a complete binary Git patch between exact commits."""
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
        os.replace(temporary, destination)
        directory = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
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
    _check_submodules(path)
    _git(path, ["add", "--all", "--", "."])
    staged = _git(path, ["diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv"], check=False)
    if staged.returncode not in (0, 1):
        raise GitError("Cannot inspect staged worker snapshot.")
    if staged.returncode == 1:
        _git(path, ["commit", "--no-verify", "--no-gpg-sign", "-m", "Jarvis: preserve worker snapshot"])
    head = current_head(path)
    assert_clean(path)
    artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
    patch = export_patch(path, base_sha, head, artifacts / f"changes-{head}.patch")
    record.update({"status": "snapshotted", "snapshot_commit": head, "patch": patch})
    _write_record(path.parent, record)
    return {"commit": head, "patch": patch, "changed": _different(path, base_sha, head)}


@contextmanager
def _integration_lock(path: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as exc:
        raise GitError("Managed integration currently requires Linux/WSL file locking.") from exc
    lock_path = path.parent / "integration.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise GitError(f"Cannot open integration ownership lock: {exc}") from exc
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GitError("Integration is owned by another live operation.")
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def integration_contains(integration_path: str | Path, worker_commit: str) -> bool:
    """Recognize a completed integration after a crash before database update.

    Receipts are written before the branch advances. A receipt is evidence only
    when its exact result commit is present in this integration's ancestry.
    Worker-provided commit message trailers alone are never trusted.
    """
    record, info = _load_record(integration_path)
    if record.get("kind") != "integration":
        raise GitError("Integration receipts belong only to an integration worktree.")
    path = Path(info["root"])
    worker_commit = _commit(path, worker_commit)
    if _is_ancestor(path, worker_commit, info["head"]):
        return True
    receipt = _read_integration_receipt(path, info, worker_commit)
    if receipt is None:
        return False
    result_commit = _commit(path, receipt.get("result_commit"))
    return _is_ancestor(path, result_commit, info["head"])


def _read_integration_receipt(path: Path, info: dict[str, str],
                              worker_commit: str) -> dict[str, Any] | None:
    receipt_path = path.parent / "receipts" / f"{worker_commit}.json"
    if not receipt_path.exists():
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
    return receipt


def integration_result(integration_path: str | Path, worker_commit: str,
                       expected_previous: str | None = None) -> str | None:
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
    receipt = _read_integration_receipt(path, info, worker_commit)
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
    _atomic_json(path.parent / "receipts" / f"{worker_commit}.json", {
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
        if integration_contains(path, commit):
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
            staged = _git(candidate_path, ["diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv"], check=False)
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
        _git(path, ["merge", "--ff-only", "--no-edit", target])
        result = current_head(path)
        if result != target:
            raise GitError("Integration did not reach its expected snapshot; inspect preserved worktrees.")
        record.update({"status": "integrated", "head": result, "last_worker_commit": commit})
        _write_record(path.parent, record)
        if candidate_path is not None:
            candidate_record, _ = _load_record(candidate_path)
            candidate_record["status"] = "integrated"
            _write_record(candidate_path.parent, candidate_record)
        return result
