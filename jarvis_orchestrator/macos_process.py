"""Experimental macOS identity inspection for the existing gated POSIX runner.

psutil is an optional Darwin-only dependency. Never use Process.wait(),
Popen.poll(), or wait_procs() here: the unreaped leader pins the group ID until
the shared runner has completed group cleanup. This is process management,
not containment of hostile commands which deliberately call setsid().
"""
from __future__ import annotations

import math
import os


def _psutil():
    try:
        import psutil
    except ImportError as error:
        from .process import ProcessError
        raise ProcessError(
            'macOS support is experimental and requires the optional dependency: '
            'install jarvis-orchestrator[macos] with the same Python interpreter.'
        ) from error
    return psutil


def require_macos() -> None:
    _psutil()


def _created(process) -> str:
    created = process.create_time()
    if not isinstance(created, (float, int)) or not math.isfinite(created) or created <= 0:
        raise ValueError('Process creation time is unavailable')
    return float(created).hex()


def process_start_token(pid: int) -> str | None:
    if type(pid) is not int or pid <= 1:
        return None
    psutil = _psutil()
    try:
        # Fresh objects avoid process_iter's cached identities. Creation time
        # already contains the boot's epoch; do not add a wall-clock-derived
        # boot_time which could drift after clock synchronization.
        return 'darwin:' + _created(psutil.Process(pid))
    except (psutil.Error, OSError, ValueError):
        return None


def proc_info(pid: int) -> tuple[str, int, int, str] | None:
    psutil = _psutil()
    try:
        process = psutil.Process(pid)
        created = _created(process)
        status = process.status()
        group, session = os.getpgid(pid), os.getsid(pid)
        if _created(psutil.Process(pid)) != created:
            raise OSError('Process identity changed during inspection')
        state = 'Z' if status == psutil.STATUS_ZOMBIE else 'X' if status == psutil.STATUS_DEAD else 'R'
        return state, group, session, created
    except psutil.ZombieProcess as error:
        # ZombieProcess subclasses NoSuchProcess. A zombie is NOT absent.
        raise OSError('Cannot establish zombie process identity') from error
    except (psutil.NoSuchProcess, ProcessLookupError):
        return None
    except psutil.AccessDenied as error:
        raise OSError('Cannot inspect owned process identity') from error


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def group_has_live_members(pgid: int) -> bool:
    psutil = _psutil()
    if not _group_exists(pgid):
        return False
    uncertain = False
    try:
        # Query group before status, so unreadable unrelated system processes
        # do not unnecessarily prevent cleanup of our own group.
        for pid in psutil.pids():
            try:
                if os.getpgid(pid) != pgid:
                    continue
                status = psutil.Process(pid).status()
                if status not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                    return True
            except psutil.ZombieProcess:
                continue
            except (psutil.NoSuchProcess, ProcessLookupError):
                continue
            except (psutil.AccessDenied, PermissionError):
                uncertain = True
    except (psutil.Error, OSError):
        uncertain = True
    return uncertain and _group_exists(pgid)


def signal_group(pgid: int, sig: int) -> None:
    """Signal an already-owned group without treating its zombies as denial.

    Darwin's killpg1 excludes SZOMB members before checking whether any target
    was signalable. A group containing only our unreaped leader can therefore
    return EPERM, even though no live process remains to stop. Keep that leader
    pinned, and accept this case only after a complete group inspection; an
    unreadable or live member must still propagate the permission failure.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        if group_has_live_members(pgid):
            raise


def exit_status_without_reaping(proc) -> int | None:
    psutil = _psutil()
    from .process import ProcessError
    expected = getattr(proc, '_jarvis_start_token', None)
    if not expected or proc.returncode is not None:
        raise ProcessError('Managed child no longer pins its original process identity.')
    try:
        current = psutil.Process(proc.pid)
        if 'darwin:' + _created(current) != expected:
            raise ProcessError('Managed child process identity changed before cleanup.')
        status = current.status()
        if process_start_token(proc.pid) != expected:
            raise ProcessError('Managed child process identity changed during inspection.')
    except psutil.ZombieProcess:
        # A zombie whose creation identity cannot be read is not sufficient
        # authority to signal a numeric process group after external reaping.
        if process_start_token(proc.pid) != expected:
            raise ProcessError('Cannot establish managed zombie identity before cleanup.')
        status = psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess as error:
        raise ProcessError('Managed child was reaped outside its process owner.') from error
    except psutil.AccessDenied as error:
        raise ProcessError('Cannot inspect managed child without reaping it.') from error
    except (OSError, ValueError) as error:
        raise ProcessError('Cannot establish managed child identity before cleanup.') from error
    # The shared runner only needs a completion marker here. The actual exit
    # status is read with Popen.wait() after all group signals are finished.
    return 0 if status in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD} else None
