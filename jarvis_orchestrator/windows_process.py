"""Native Windows process ownership, bounded I/O and recoverable job receipts.

Requires Windows 10 or newer. A command is created suspended *inside* a Job
Object; it cannot run before on_spawn commits its creation-time/job receipt.
The job forbids breakaway and kills its process tree when the coordinator's
last handle closes. No POSIX emulation, implicit command shell or PID-only kill
is used. Job Objects are process containment, not a security sandbox.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Mapping
import uuid

from .process import ProcessError, ProcessResult


_TAIL_BYTES = 64 * 1024
_CLEANUP_LIMIT = 2.0
_JOB_PREFIX = "Local\\Jarvis-"
_RECEIPT = re.compile(r"winjob:([1-9][0-9]*):([0-9a-f]{32})\Z")
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_ERROR_BROKEN_PIPE = 109
_ERROR_INVALID_PARAMETER = 87
_ERROR_FILE_NOT_FOUND = 2


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE)]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class _BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BASIC_LIMIT_INFORMATION), ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


def _kernel_api():
    if os.name != "nt":
        raise ProcessError("The native Windows runner requires Windows 10 or newer.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        "OpenJobObjectW": ([wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "IsProcessInJob": ([wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "GetProcessTimes": ([wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "GetExitCodeProcess": ([wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
        "CreatePipe": ([ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                        ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD], wintypes.BOOL),
        "SetHandleInformation": ([wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD], wintypes.BOOL),
        "PeekNamedPipe": ([wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                           ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "ReadFile": ([wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p], wintypes.BOOL),
        "WriteFile": ([wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p], wintypes.BOOL),
        "InitializeProcThreadAttributeList": ([ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                               ctypes.POINTER(ctypes.c_size_t)], wintypes.BOOL),
        "UpdateProcThreadAttribute": ([ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                       ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], wintypes.BOOL),
        "DeleteProcThreadAttributeList": ([ctypes.c_void_p], None),
        "CreateProcessW": ([wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                            wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                            ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION)], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    return kernel


_kernel = _kernel_api() if os.name == "nt" else None


def _error(operation: str) -> ProcessError:
    number = ctypes.get_last_error()
    return ProcessError(f"{operation} failed: {ctypes.WinError(number)}")


def _close(handle) -> None:
    if handle:
        _kernel.CloseHandle(handle)


def _creation_time(handle) -> int:
    creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
    if not _kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                    ctypes.byref(kernel_time), ctypes.byref(user_time)):
        raise _error("Reading process creation identity")
    return (creation.dwHighDateTime << 32) | creation.dwLowDateTime


def _exit_code(handle) -> int | None:
    waited = _kernel.WaitForSingleObject(handle, 0)
    if waited == _WAIT_TIMEOUT:
        return None
    if waited != _WAIT_OBJECT_0:
        raise _error("Observing managed process")
    result = wintypes.DWORD()
    if not _kernel.GetExitCodeProcess(handle, ctypes.byref(result)):
        raise _error("Reading managed process exit status")
    return result.value


def _open_process(pid: int):
    handle = _kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if handle:
        return handle
    if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER:
        return None  # no such process; access denied remains uncertain
    raise _error("Opening process identity")


def process_start_token(pid: int) -> str | None:
    """Creation identity for coordinator liveness; it grants no kill authority."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 1 < pid <= 0xFFFFFFFF:
        return None
    handle = None
    try:
        handle = _open_process(pid)
        if not handle or _exit_code(handle) is not None:
            return None
        return f"win:{_creation_time(handle)}"
    except (OSError, ProcessError):
        return None
    finally:
        _close(handle)


def _active_processes(job) -> int:
    information = _BASIC_ACCOUNTING_INFORMATION()
    if not _kernel.QueryInformationJobObject(job, 1, ctypes.byref(information),
                                             ctypes.sizeof(information), None):
        raise _error("Inspecting managed job")
    return information.ActiveProcesses


def _terminate(job) -> None:
    if _active_processes(job) and not _kernel.TerminateJobObject(job, 1):
        raise _error("Terminating managed job")


def _finish_job(job, process=None) -> bool:
    _terminate(job)
    deadline = time.monotonic() + _CLEANUP_LIMIT
    # Job accounting can reach zero before the terminated process handle is
    # signalled. Keep the pinned leader handle until both observations agree;
    # otherwise a protocol error could return while its target still appears
    # live to immediate recovery/receipt checks.
    while _active_processes(job) or (process is not None and _exit_code(process) is None):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def stop_owned_process(pid: int, start_token: str | None) -> bool:
    """Terminate only a creation-verified named job, or confirm its absence.

    The random job name survives the leader's exit while a job handle exists.
    Opening the receipt's job pins that kernel object before any termination.
    A live reused PID or an inaccessible job remains blocked, never guessed.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or not 1 < pid <= 0xFFFFFFFF:
        return False
    if not isinstance(start_token, str):
        return False
    match = _RECEIPT.fullmatch(start_token)
    if not match:
        return False
    expected, nonce = int(match.group(1)), match.group(2)
    process = job = None
    try:
        process = _open_process(pid)
        live = process is not None and _exit_code(process) is None
        if live and _creation_time(process) != expected:
            return False
        job = _kernel.OpenJobObjectW(0x0004 | 0x0008, False, _JOB_PREFIX + nonce)
        if not job:
            return ctypes.get_last_error() == _ERROR_FILE_NOT_FOUND and not live
        if live:
            contained = wintypes.BOOL()
            if not _kernel.IsProcessInJob(process, job, ctypes.byref(contained)) or not contained.value:
                return False
        return _finish_job(job, process)
    except (OSError, ProcessError):
        return False
    finally:
        _close(job)
        _close(process)


def _resolve_argv(argv: list[str], env: Mapping[str, str], cwd: str | Path) -> list[str]:
    # Passing lpApplicationName avoids Windows' ambiguous unquoted-path search.
    path = next((value for key, value in env.items() if key.upper() == "PATH"), os.defpath)
    candidate = Path(argv[0])
    if ("/" in argv[0] or "\\" in argv[0]) and not candidate.is_absolute():
        candidate = Path(cwd) / candidate
    executable = shutil.which(str(candidate), path=path)
    if executable is None:
        if candidate.is_file():
            executable = str(candidate.resolve())
        else:
            raise ProcessError(f"Executable was not found: {argv[0]}")
    executable_path = Path(executable).resolve()
    if executable_path.suffix.lower() not in {".cmd", ".bat"}:
        return [str(executable_path), *argv[1:]]
    # npm's shims are scripts, not PE executables. Unwrap the installed known
    # entrypoint rather than interpreting user/model arguments with cmd.exe.
    entries = {
        "npm": Path("node_modules/npm/bin/npm-cli.js"),
        "npx": Path("node_modules/npm/bin/npx-cli.js"),
        "codex": Path("node_modules/@openai/codex/bin/codex.js"),
        "pnpm": Path("node_modules/pnpm/bin/pnpm.cjs"),
        "yarn": Path("node_modules/yarn/bin/yarn.js"),
    }
    relative = entries.get(executable_path.stem.lower())
    entry = executable_path.parent / relative if relative else None
    node = executable_path.with_name("node.exe")
    node_executable = str(node) if node.is_file() else shutil.which("node.exe", path=path)
    if entry is not None and entry.is_file() and node_executable:
        return [str(Path(node_executable).resolve()), str(entry), *argv[1:]]
    raise ProcessError(
        f"Windows batch launcher cannot be executed without a shell: {executable_path.name}. "
        "Use its native executable or a trusted explicit interpreter command. "
        "For Codex installed through npm, keep node.exe and the @openai/codex package available."
    )


class _Launch:
    def __init__(self):
        self.job = self.process = self.thread = None
        self.pid = 0
        self.token = ""
        self.stdout = self.stderr = self.stdin = None

    def close(self) -> None:
        for name in ("thread", "process", "stdin", "stdout", "stderr", "job"):
            _close(getattr(self, name))
            setattr(self, name, None)


def _pipe(parent_reads: bool):
    read, write = wintypes.HANDLE(), wintypes.HANDLE()
    security = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    if not _kernel.CreatePipe(ctypes.byref(read), ctypes.byref(write), ctypes.byref(security), 0):
        raise _error("Creating managed process pipe")
    parent, child = (read.value, write.value) if parent_reads else (write.value, read.value)
    if not _kernel.SetHandleInformation(parent, 1, 0):  # HANDLE_FLAG_INHERIT
        _close(read.value)
        _close(write.value)
        raise _error("Restricting pipe inheritance")
    return parent, child


def _launch_suspended(argv: list[str], cwd: str | Path, env: Mapping[str, str]) -> _Launch:
    launch = _Launch()
    children = []
    attributes = None
    initialized = False
    try:
        nonce = uuid.uuid4().hex
        ctypes.set_last_error(0)
        launch.job = _kernel.CreateJobObjectW(None, _JOB_PREFIX + nonce)
        if not launch.job:
            raise _error("Creating managed process job")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: never join another job
            raise ProcessError("Managed job name unexpectedly already exists; refusing launch.")
        limits = _EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE, no BREAKAWAY
        if not _kernel.SetInformationJobObject(launch.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise _error("Setting managed job containment")
        launch.stdout, stdout_child = _pipe(True)
        children.append(stdout_child)
        launch.stderr, stderr_child = _pipe(True)
        children.append(stderr_child)
        launch.stdin, stdin_child = _pipe(False)
        children.append(stdin_child)
        size = ctypes.c_size_t()
        _kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        if not size.value:
            raise _error("Sizing Windows process attributes")
        attributes = ctypes.create_string_buffer(size.value)
        if not _kernel.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
            raise _error("Creating Windows process attributes")
        initialized = True
        jobs = (wintypes.HANDLE * 1)(launch.job)
        inherited = (wintypes.HANDLE * 3)(stdin_child, stdout_child, stderr_child)
        # JOB_LIST requests assignment as part of creation, avoiding a separate
        # user-space CreateProcess -> AssignToJob gap. CREATE_SUSPENDED keeps
        # target execution gated regardless of the creation call's outcome.
        for attribute, value in ((0x0002000D, jobs), (0x00020002, inherited)):
            if not _kernel.UpdateProcThreadAttribute(attributes, 0, attribute, ctypes.byref(value),
                                                      ctypes.sizeof(value), None, None):
                raise _error("Setting Windows process attributes (Windows 10+ required)")
        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        startup.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = stdin_child
        startup.StartupInfo.hStdOutput = stdout_child
        startup.StartupInfo.hStdError = stderr_child
        startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
        information = _PROCESS_INFORMATION()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        # Windows needs SystemRoot even in an otherwise intentionally minimal
        # environment. It is an OS path, not account/auth configuration.
        environment = dict(env)
        if not any(key.upper() == "SYSTEMROOT" for key in environment):
            system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT")
            if system_root:
                environment["SystemRoot"] = system_root
        block = ctypes.create_unicode_buffer("\0".join(f"{key}={environment[key]}" for key in sorted(environment, key=str.upper)) + "\0")
        flags = 0x00000004 | 0x00000400 | 0x00080000 | 0x08000000
        if not _kernel.CreateProcessW(argv[0], command, None, None, True, flags, block,
                                      str(Path(cwd).resolve()), ctypes.byref(startup), ctypes.byref(information)):
            raise _error("Creating suspended managed process")
        launch.process, launch.thread = information.hProcess, information.hThread
        launch.pid = information.dwProcessId
        launch.token = f"winjob:{_creation_time(launch.process)}:{nonce}"
        return launch
    except BaseException:
        # KILL_ON_JOB_CLOSE also covers failures after creation, before receipt.
        try:
            if launch.job and launch.process:
                if not _finish_job(launch.job, launch.process):
                    raise ProcessError("Suspended Windows job cleanup could not be confirmed.")
        finally:
            launch.close()
        raise
    finally:
        if initialized:
            _kernel.DeleteProcThreadAttributeList(attributes)
        for child in children:
            _close(child)


def _read_available(handle) -> bytes | None:
    """Read at most 64 KiB without waiting for output; None marks real EOF."""
    available = wintypes.DWORD()
    if not _kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
        if ctypes.get_last_error() == _ERROR_BROKEN_PIPE:
            return None
        raise _error("Inspecting process output pipe")
    if not available.value:
        return b""
    buffer = ctypes.create_string_buffer(min(available.value, 64 * 1024))
    amount = wintypes.DWORD()
    if not _kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(amount), None):
        if ctypes.get_last_error() == _ERROR_BROKEN_PIPE:
            return None
        raise _error("Reading process output pipe")
    return buffer.raw[:amount.value]


def run_process(
    argv: list[str], cwd: str | Path, env: Mapping[str, str], log_dir: str | Path,
    timeout: float, cancel: Callable[[], bool] | None = None,
    on_json_event: Callable[[dict], None] | None = None,
    on_spawn: Callable[[int, str | None], None] | None = None,
    stdin_text: str | None = None, max_output_bytes: int = 8_388_608,
    strict_json: bool = False,
) -> ProcessResult:
    if os.name != "nt":
        raise ProcessError("The native Windows runner requires Windows 10 or newer.")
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
    if any(not isinstance(key, str) or not isinstance(value, str) or not key or "=" in key or
           "\x00" in key or "\x00" in value for key, value in env.items()):
        raise ValueError("Environment must contain string names and values without NUL or '=' in names.")
    input_bytes = (stdin_text or "").encode("utf-8")
    directory = Path(log_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = time.monotonic()
    timed_out = cancelled = output_limit = False
    tails = {"stdout": bytearray(), "stderr": bytearray()}
    json_buffer = bytearray()
    stdout_truncated = False
    captured = 0
    logs = {}
    launch = None
    job_finished = False
    writer = None
    writer_errors = []
    input_handle = None
    input_stop = threading.Event()
    input_lock = threading.Lock()

    def json_line(line: bytes) -> None:
        if (on_json_event is None and not strict_json) or not line.strip():
            return
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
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
        logs[name].write(accepted)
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

    def close_input() -> None:
        nonlocal input_handle
        with input_lock:
            handle, input_handle = input_handle, None
            _close(handle)

    def send_input() -> None:
        try:
            offset = 0
            while offset < len(input_bytes):
                chunk = ctypes.create_string_buffer(input_bytes[offset:offset + 64 * 1024])
                amount = wintypes.DWORD()
                with input_lock:
                    if input_stop.is_set() or input_handle is None:
                        return
                    if not _kernel.WriteFile(input_handle, chunk, len(chunk) - 1, ctypes.byref(amount), None):
                        if ctypes.get_last_error() in {_ERROR_BROKEN_PIPE, 232, 995}:
                            return
                        raise _error("Writing process input pipe")
                if not amount.value:
                    raise ProcessError("Writing process input pipe made no progress.")
                offset += amount.value
        except BaseException as error:
            writer_errors.append(error)
        finally:
            close_input()

    try:
        logs["stdout"] = (directory / "stdout.log").open("xb", buffering=0)
        logs["stderr"] = (directory / "stderr.log").open("xb", buffering=0)
        if cancel is not None and cancel():
            return ProcessResult(1, False, True, False, "", "", time.monotonic() - started)
        resolved = _resolve_argv(argv, env, cwd)
        launch = _launch_suspended(resolved, cwd, env)
        if on_spawn is not None:
            on_spawn(launch.pid, launch.token)
        cancelled = cancel is not None and bool(cancel())
        timed_out = time.monotonic() - started >= timeout
        if not cancelled and not timed_out:
            resumed = _kernel.ResumeThread(launch.thread)
            if resumed != 1:
                raise ProcessError("Managed process did not have exactly one suspended primary thread.")
        _close(launch.thread)
        launch.thread = None
        if input_bytes and not cancelled and not timed_out:
            # Transfer before Thread.start(): a failed/interrupted start must
            # never leave both the launch object and writer closing one handle.
            input_handle, launch.stdin = launch.stdin, None
            writer = threading.Thread(target=send_input, daemon=True,
                                      name=f"jarvis-stdin-{launch.pid}")
            writer.start()
        else:
            _close(launch.stdin)
            launch.stdin = None
        remaining = {"stdout", "stderr"}
        stop_started = None
        returncode = None
        while True:
            returncode = _exit_code(launch.process)
            if stop_started is None:
                cancelled = cancelled or (cancel is not None and bool(cancel()))
                timed_out = timed_out or time.monotonic() - started >= timeout
                if returncode is not None or cancelled or timed_out or output_limit:
                    stop_started = time.monotonic()
                    _terminate(launch.job)
            received = False
            for name in ("stdout", "stderr"):
                if name not in remaining:
                    continue
                chunk = _read_available(getattr(launch, name))
                if chunk is None:
                    remaining.remove(name)
                    if name == "stdout" and json_buffer:
                        if not stdout_truncated:
                            json_line(bytes(json_buffer))
                        json_buffer.clear()
                elif chunk:
                    received = True
                    capture(name, chunk)
            if writer_errors:
                raise writer_errors[0]
            if returncode is not None and not remaining:
                break
            if stop_started is not None and time.monotonic() - stop_started > _CLEANUP_LIMIT:
                raise ProcessError("Command left live processes or open pipes after Windows job cleanup.")
            if not received:
                time.sleep(0.005)
        if not _finish_job(launch.job, launch.process):
            raise ProcessError("Managed Windows job did not terminate; task cannot be accepted.")
        job_finished = True
        if cancel is not None and cancel():
            cancelled = True
        return ProcessResult(
            returncode=returncode, timed_out=timed_out, cancelled=cancelled, output_limit=output_limit,
            stdout_tail=tails["stdout"].decode("utf-8", errors="replace"),
            stderr_tail=tails["stderr"].decode("utf-8", errors="replace"),
            duration=time.monotonic() - started,
        )
    finally:
        cleanup_error = None
        if launch is not None:
            try:
                if not job_finished and not _finish_job(launch.job, launch.process):
                    cleanup_error = ProcessError("Windows job cleanup could not be confirmed; keep its process receipt.")
            except BaseException as error:
                cleanup_error = error
            finally:
                if writer is not None:
                    input_stop.set()
                    try:
                        writer.join(timeout=_CLEANUP_LIMIT)
                    except RuntimeError:
                        # Thread.start can fail before creating a thread. A
                        # concurrently starting writer checks input_stop while
                        # holding the same handle lock, before every write.
                        pass
                    except BaseException as error:
                        cleanup_error = error
                    if writer.is_alive():
                        cleanup_error = ProcessError("Windows process stdin remained open after job cleanup.")
                    else:
                        close_input()
                        if writer_errors and cleanup_error is None:
                            cleanup_error = writer_errors[0]
                else:
                    close_input()
                launch.close()
        for handle in logs.values():
            handle.close()
        if cleanup_error is not None:
            raise cleanup_error
