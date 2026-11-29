"""Bounded subprocess execution and identity-checked process recovery.

Each command gets a new session/process group. Cleanup covers that managed
group; it is not a cgroup or a boundary against commands deliberately escaping
with setsid(). A private execution gate prevents target code running before its
process identity is durably recorded. Artifacts are never silently overwritten.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
from typing import Callable, Mapping


class ProcessError(RuntimeError):
    """The process could not be managed without weakening an invariant."""


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    timed_out: bool
    cancelled: bool
    output_limit: bool
    stdout_tail: str
    stderr_tail: str
    duration: float


_TAIL_BYTES = 64 * 1024
_TERM_GRACE = 0.25
_CLEANUP_LIMIT = 2.0


def _require_linux() -> None:
    if sys.platform == "darwin":
        from .macos_process import require_macos
        require_macos()
        return
    if not sys.platform.startswith("linux") or not Path("/proc/self/stat").exists():
        raise ProcessError("Process management currently supports Linux/WSL with /proc only.")


def _proc_info(pid: int) -> tuple[str, int, int, str] | None:
    """Return state, process group, session and start ticks, including zombies."""
    if sys.platform == "darwin":
        from .macos_process import proc_info
        return proc_info(pid)
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # comm can itself contain spaces and parentheses. Fields follow its final ).
    fields = text.rsplit(")", 1)[1].split()
    return fields[0], int(fields[2]), int(fields[3]), fields[19]


def process_start_token(pid: int) -> str | None:
    """A platform-specific creation identity, never a bare reusable PID."""
    if os.name == "nt":
        from .windows_process import process_start_token as windows_token
        return windows_token(pid)
    if sys.platform == "darwin":
        from .macos_process import process_start_token as macos_token
        return macos_token(pid)
    _require_linux()
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    try:
        info = _proc_info(pid)
        if info is None:
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{info[3]}"
    except (OSError, IndexError, ValueError):
        return None


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_has_live_members(pgid: int) -> bool:
    """Ignore dead zombies awaiting their parent's/reaper's wait()."""
    if sys.platform == "darwin":
        from .macos_process import group_has_live_members
        return group_has_live_members(pgid)
    if not _group_exists(pgid):
        return False
    uncertain = False
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            info = _proc_info(int(entry.name))
            if info and info[1] == pgid and info[0] not in {"Z", "X"}:
                return True
        except (OSError, ValueError, IndexError):
            uncertain = True
    return uncertain and _group_exists(pgid)


def _signal_group(pgid: int, sig: int) -> None:
    if sys.platform == "darwin":
        from .macos_process import signal_group
        return signal_group(pgid, sig)
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _exit_status_without_reaping(proc: subprocess.Popen) -> int | None:
    """Observe completion while the child still pins its process-group ID.

    Popen.poll() reaps an exited leader. Sending later cleanup signals to that
    numeric group ID could then affect a reused ID. Keep the zombie until all
    group signals are finished, and only then let Popen.wait() reap it.
    """
    if sys.platform == "darwin":
        from .macos_process import exit_status_without_reaping
        return exit_status_without_reaping(proc)
    try:
        status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError as error:
        raise ProcessError("Managed child was reaped outside its process owner.") from error
    if status is None:
        return None
    if status.si_code == os.CLD_EXITED:
        return status.si_status
    return -status.si_status


def _finish_managed_group(pgid: int) -> bool:
    """Only for a process group this live invocation created itself."""
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + _TERM_GRACE
    while time.monotonic() < deadline:
        if not _group_has_live_members(pgid):
            return True
        time.sleep(0.01)
    _signal_group(pgid, signal.SIGKILL)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not _group_has_live_members(pgid):
            return True
        time.sleep(0.01)
    return not _group_has_live_members(pgid)


def stop_owned_process(pid: int, start_token: str | None) -> bool:
    """Stop only an identity-verified owned session, or confirm it is absent.

    A missing leader with a surviving group is ambiguous after a restart and
    returns False. Likewise a reused PID or a process that is not its own
    session/group leader must never be signalled by this API.
    """
    if os.name == "nt":
        from .windows_process import stop_owned_process as windows_stop
        return windows_stop(pid, start_token)
    _require_linux()
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        info = _proc_info(pid)
        if info is None:
            return not _group_exists(pid)
        if not start_token or process_start_token(pid) != start_token:
            return False
        if info[1] != pid or info[2] != pid:
            return False
        # Re-read immediately before signalling. Never fall back to PID alone.
        if process_start_token(pid) != start_token:
            return False
        return _finish_managed_group(pid)
    except (OSError, ValueError, IndexError):
        return False


def run_process(
    argv: list[str],
    cwd: str | Path,
    env: Mapping[str, str],
    log_dir: str | Path,
    timeout: float,
    cancel: Callable[[], bool] | None = None,
    on_json_event: Callable[[dict], None] | None = None,
    on_spawn: Callable[[int, str | None], None] | None = None,
    stdin_text: str | None = None,
    max_output_bytes: int = 8_388_608,
    strict_json: bool = False,
) -> ProcessResult:
    """Execute without a shell; retain bounded logs/tails and stream JSONL.

    max_output_bytes is a combined stdout+stderr disk limit. JSON line buffering
    is bounded by that same limit, including output without newlines. JSONL
    events are delivered while the child is alive and also on a nonzero exit.
    Callback failures propagate after cleanup. Logs are stdout.log/stderr.log.
    on_spawn must commit its identity receipt before returning. The target is
    gated until then; coordinator death before release cannot launch it.
    strict_json requires every nonempty stdout line to be a JSON object, so a
    malformed terminal event cannot be ignored by a protocol consumer.
    """
    if os.name == "nt":
        from .windows_process import run_process as windows_run
        return windows_run(
            argv=argv, cwd=cwd, env=env, log_dir=log_dir, timeout=timeout,
            cancel=cancel, on_json_event=on_json_event, on_spawn=on_spawn,
            stdin_text=stdin_text, max_output_bytes=max_output_bytes,
            strict_json=strict_json,
        )
    _require_linux()
    if not isinstance(argv, list) or not argv or any(
        not isinstance(arg, str) or "\x00" in arg for arg in argv
    ) or not argv[0]:
        raise ValueError("argv must be a nonempty list of strings without NUL.")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number.")
    if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes < 1:
        raise ValueError("max_output_bytes must be a positive integer.")
    if stdin_text is not None and not isinstance(stdin_text, str):
        raise ValueError("stdin_text must be a string or None.")
    if not isinstance(strict_json, bool):
        raise ValueError("strict_json must be boolean.")
    # Reject an unencodable prompt before opening the execution gate. A late
    # encoding failure must not start a target that never receives its input.
    input_bytes = (stdin_text or "").encode("utf-8")

    directory = Path(log_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = time.monotonic()
    timed_out = cancelled = output_limit = False
    tails = {"stdout": bytearray(), "stderr": bytearray()}
    json_buffer = bytearray()
    stdout_truncated = False
    captured = 0
    proc: subprocess.Popen | None = None
    gate_read: int | None = None
    gate_write: int | None = None
    selector = selectors.DefaultSelector()
    handles = {}
    group_finished = False

    def json_line(line: bytes) -> None:
        if (on_json_event is None and not strict_json) or not line.strip():
            return
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            # Valid-looking non-event stdout can exceed the JSON decoder's
            # integer/depth limits. It remains a log line, not a callback error.
            if strict_json:
                raise ProcessError("Worker stdout contains an invalid JSONL event.") from error
            return
        if isinstance(event, dict):
            if on_json_event is not None:
                on_json_event(event)
        elif strict_json:
            raise ProcessError("Worker stdout JSONL event must be an object.")

    def capture(name: str, data: bytes) -> None:
        nonlocal captured, output_limit, stdout_truncated
        room = max_output_bytes - captured
        accepted = data[:room]
        if len(data) > room:
            output_limit = True
            if name == "stdout":
                stdout_truncated = True
        if not accepted:
            return
        handles[name].write(accepted)
        captured += len(accepted)
        tails[name].extend(accepted)
        if len(tails[name]) > _TAIL_BYTES:
            del tails[name][:-_TAIL_BYTES]
        if name == "stdout" and (on_json_event is not None or strict_json):
            json_buffer.extend(accepted)
            while True:
                end = json_buffer.find(b"\n")
                if end < 0:
                    break
                line = bytes(json_buffer[:end])
                del json_buffer[:end + 1]
                json_line(line)

    def close_pipe(stream) -> None:
        try:
            selector.unregister(stream)
        except (KeyError, ValueError):
            pass
        stream.close()

    try:
        # Exclusive creation prevents a retry from overwriting earlier evidence.
        handles["stdout"] = (directory / "stdout.log").open("xb", buffering=0)
        handles["stderr"] = (directory / "stderr.log").open("xb", buffering=0)
        if cancel is not None and cancel():
            cancelled = True
            return ProcessResult(-signal.SIGTERM, False, True, False, "", "", time.monotonic() - started)
        # Python bootstrap runs in isolation. Send the original environment
        # only after durable ownership, so bootstrap locale/startup behavior
        # cannot modify the target's environment or run configured user code.
        launch = json.dumps({"argv": argv, "env": dict(env)}, ensure_ascii=True, allow_nan=False).encode("utf-8")
        gate_read, gate_write = os.pipe()
        helper = Path(__file__).resolve().with_name("_exec_gate.py")
        proc = subprocess.Popen(
            [str(Path(sys.executable).resolve()), "-I", "-S", str(helper), str(gate_read), str(len(launch))],
            cwd=cwd, env={}, shell=False,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, close_fds=True, pass_fds=(gate_read,),
        )
        os.close(gate_read)
        gate_read = None
        token = process_start_token(proc.pid)
        if token is None:
            raise ProcessError("Could not record a process start identity; refusing untracked execution.")
        if sys.platform == "darwin":
            # psutil cannot use waitid(WNOWAIT) on Darwin. Preserve the original
            # creation identity for every subsequent non-reaping observation.
            proc._jarvis_start_token = token
        if on_spawn is not None:
            on_spawn(proc.pid, token)
        cancelled = cancel is not None and bool(cancel())
        timed_out = time.monotonic() - started >= timeout
        if not cancelled and not timed_out:
            pending_launch = memoryview(launch)
            os.set_blocking(gate_write, False)
            selector.register(gate_write, selectors.EVENT_WRITE)
            while pending_launch:
                cancelled = cancel is not None and bool(cancel())
                timed_out = time.monotonic() - started >= timeout
                if cancelled or timed_out:
                    break
                for _, _ in selector.select(0.03):
                    try:
                        written = os.write(gate_write, pending_launch[:64 * 1024])
                    except BlockingIOError:
                        continue
                    except BrokenPipeError as error:
                        raise ProcessError("Worker execution gate closed before release.") from error
                    pending_launch = pending_launch[written:]
            selector.unregister(gate_write)
        os.close(gate_write)
        gate_write = None
        for name in ("stdout", "stderr"):
            stream = getattr(proc, name)
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        pending = memoryview(input_bytes)
        input_offset = 0
        if proc.stdin is not None:
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
        stop_started: float | None = None
        killed = False
        while True:
            now = time.monotonic()
            returncode = _exit_status_without_reaping(proc)
            if stop_started is None:
                if cancel is not None and cancel():
                    cancelled = True
                now = time.monotonic()
                if now - started >= timeout:
                    timed_out = True
            # Even a normally exiting parent may leave children/pipe handles.
            if stop_started is None and (returncode is not None or timed_out or cancelled or output_limit):
                stop_started = now
                _signal_group(proc.pid, signal.SIGTERM)
                if proc.stdin is not None and not proc.stdin.closed:
                    close_pipe(proc.stdin)
            if stop_started is not None and not killed and now - stop_started >= _TERM_GRACE:
                _signal_group(proc.pid, signal.SIGKILL)
                killed = True
            if returncode is not None and not selector.get_map():
                break

            for key, _ in selector.select(0.03):
                stream, name = key.fileobj, key.data
                if name == "stdin":
                    try:
                        amount = os.write(stream.fileno(), pending[input_offset:input_offset + 64 * 1024])
                        input_offset += amount
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        close_pipe(stream)
                        continue
                    if input_offset == len(pending):
                        close_pipe(stream)
                    continue
                try:
                    chunk = os.read(stream.fileno(), 64 * 1024)
                except BlockingIOError:
                    continue
                if chunk:
                    capture(name, chunk)
                else:
                    close_pipe(stream)
                    if name == "stdout" and json_buffer:
                        # A clipped prefix can happen to be a valid JSON object
                        # even though the original line was not. Only a real
                        # EOF on an untruncated stream may finish a JSONL event.
                        if not stdout_truncated:
                            json_line(bytes(json_buffer))
                        json_buffer.clear()
            if returncode is not None and not selector.get_map():
                break
            if stop_started is not None and time.monotonic() - stop_started > _CLEANUP_LIMIT:
                raise ProcessError("Command left live processes or open pipes after process-group cleanup.")

        if not _finish_managed_group(proc.pid):
            raise ProcessError("Managed process group did not terminate; task cannot be accepted.")
        group_finished = True
        # Final events can themselves request a stop (for example, observed
        # usage exhausting the run budget) after the child has already exited.
        if cancel is not None and cancel():
            cancelled = True
        proc.wait(timeout=1)
        return ProcessResult(
            returncode=proc.returncode,
            timed_out=timed_out, cancelled=cancelled, output_limit=output_limit,
            stdout_tail=tails["stdout"].decode("utf-8", errors="replace"),
            stderr_tail=tails["stderr"].decode("utf-8", errors="replace"),
            duration=time.monotonic() - started,
        )
    finally:
        # Closing the sole release writer is fail-closed even if no durable
        # callback succeeded. A killed coordinator gets the same kernel EOF.
        for descriptor in (gate_read, gate_write):
            if descriptor is not None:
                os.close(descriptor)
        try:
            if proc is not None:
                try:
                    if not group_finished:
                        # External SIGCHLD handlers/automatic reaping must not
                        # turn an exception path into signals to an unpinned PID.
                        _exit_status_without_reaping(proc)
                        _finish_managed_group(proc.pid)
                finally:
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            if proc is not None:
                for name in ("stdin", "stdout", "stderr"):
                    stream = getattr(proc, name)
                    if stream is not None and not stream.closed:
                        stream.close()
            selector.close()
            for handle in handles.values():
                handle.close()
