"""Process-scoped idle-sleep protection for scheduled research."""
from contextlib import contextmanager
import ctypes
import os
import subprocess
import sys


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def hold_idle_sleep():
    """Request system-idle protection on supported platforms for this scope."""
    if sys.platform == 'darwin':
        try:
            # The parent PID also bounds the assertion if the worker is killed.
            process = subprocess.Popen(
                ['/usr/bin/caffeinate', '-i', '-w', str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            yield False
            return
        try:
            yield process.poll() is None
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass  # The helper still exits when the worker process terminates.
    elif sys.platform == 'win32':
        try:
            execution_state = ctypes.WinDLL('kernel32').SetThreadExecutionState
            execution_state.argtypes = (ctypes.c_uint32,)
            execution_state.restype = ctypes.c_uint32
            previous = execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except (AttributeError, OSError):
            yield False
            return
        try:
            yield bool(previous)
        finally:
            if previous:
                try:
                    # The worker enters and exits on one thread.
                    execution_state(previous | ES_CONTINUOUS)
                except OSError:
                    pass
    else:
        yield False
