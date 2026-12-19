"""One running copy of the app at a time.

A named Win32 mutex in the session namespace, NOT a lock file: Windows releases it the moment the
owning process ends for any reason (exit, crash, Task Manager, blue screen / reboot), so a crash
can never leave a stale lock that keeps the app from starting again (tested by killing a holder
process hard, tests/test_single_instance.py).
"""

import ctypes
from typing import Optional

MUTEX_NAME = "Local\\ReadAloudTTS_SingleInstance_Mutex_v3"
ERROR_ALREADY_EXISTS = 183


def acquire(name: str = MUTEX_NAME) -> Optional[int]:
    """The mutex handle when this is the only running copy, None when another copy holds it."""
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, False, name)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(handle)
        return None
    return handle


def release(handle: Optional[int]) -> None:
    if handle:
        _kernel32().CloseHandle(handle)


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    return k
