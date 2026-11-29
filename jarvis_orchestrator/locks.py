"""Process locks on local, regular files without following links.

On POSIX release deliberately closes without LOCK_UN: an explicitly inherited
descriptor must keep the same open-file lock alive until the coordinator has
acquired its own runtime lock. Windows byte-range locks are explicitly unlocked
then closed; they are owned by a process and not transferable by inheritance.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import stat


class FileLock:
    """An exclusive lock; contention raises BlockingIOError by default.

    The caller creates the parent directory. Existing file contents are left
    intact. Lock paths must be ordinary files, not symlinks/reparse points.
    ``blocking=True`` waits for another holder; it has no implicit timeout.
    """

    def __init__(self, path: str | Path, *, blocking: bool = False):
        self.path = Path(path)
        self.blocking = blocking
        self._fd: int | None = None

    def acquire(self) -> FileLock:
        if self._fd is not None:
            return self
        if os.name == "nt":
            descriptor = _acquire_windows(self.path, self.blocking)
        else:
            import fcntl

            descriptor = os.open(
                self.path,
                os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise OSError(errno.EINVAL, "Lock path must be a regular file", str(self.path))
                flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
                fcntl.flock(descriptor, flags)
            except BaseException:
                os.close(descriptor)
                raise
        self._fd = descriptor
        return self

    def fileno(self) -> int:
        if self._fd is None:
            raise ValueError("Lock has not been acquired or has been released.")
        return self._fd

    def release(self) -> None:
        if self._fd is not None:
            descriptor, self._fd = self._fd, None
            try:
                if os.name == "nt":
                    _unlock_windows(descriptor)
            finally:
                os.close(descriptor)

    def __enter__(self) -> FileLock:
        return self.acquire()

    def __exit__(self, *exc_info) -> None:
        self.release()


def _acquire_windows(path: Path, blocking: bool) -> int:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [("dwFileAttributes", wintypes.DWORD),
                    ("ftCreationTime", wintypes.FILETIME),
                    ("ftLastAccessTime", wintypes.FILETIME),
                    ("ftLastWriteTime", wintypes.FILETIME),
                    ("dwVolumeSerialNumber", wintypes.DWORD),
                    ("nFileSizeHigh", wintypes.DWORD), ("nFileSizeLow", wintypes.DWORD),
                    ("nNumberOfLinks", wintypes.DWORD),
                    ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(OVERLAPPED)]
    kernel.LockFileEx.restype = wintypes.BOOL

    # OPEN_REPARSE_POINT opens the link itself, so the inspection below cannot
    # be raced into following its target. Omitting FILE_SHARE_DELETE pins the
    # opened lock path until release, rather than allowing replacement.
    handle = kernel.CreateFileW(str(path.absolute()), 0xC0000000, 0x00000003,
                                None, 4, 0x00200000 | 0x00000080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor: int | None = None
    try:
        info = BY_HANDLE_FILE_INFORMATION()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if kernel.GetFileType(handle) != 1 or info.dwFileAttributes & (0x400 | 0x10):
            raise OSError(errno.EINVAL, "Lock path must be a regular file without reparse points", str(path))
        overlap = OVERLAPPED()
        flags = 2 | (0 if blocking else 1)  # EXCLUSIVE_LOCK | FAIL_IMMEDIATELY
        if not kernel.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlap)):
            error = ctypes.get_last_error()
            if error == 33:  # ERROR_LOCK_VIOLATION
                raise BlockingIOError(errno.EAGAIN, "Lock is held by another coordinator", str(path))
            raise ctypes.WinError(error)
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        os.set_inheritable(descriptor, False)
        return descriptor
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        else:
            kernel.CloseHandle(handle)
        raise


def _unlock_windows(descriptor: int) -> None:
    # Explicit unlock makes normal handoff immediate. The OS still releases
    # the byte-range lock if the process dies before reaching this function.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.DWORD, ctypes.POINTER(OVERLAPPED)]
    kernel.UnlockFileEx.restype = wintypes.BOOL
    overlap = OVERLAPPED()
    if not kernel.UnlockFileEx(msvcrt.get_osfhandle(descriptor), 0, 1, 0, ctypes.byref(overlap)):
        raise ctypes.WinError(ctypes.get_last_error())
