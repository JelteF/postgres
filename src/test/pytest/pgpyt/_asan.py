# Copyright (c) 2026, PostgreSQL Global Development Group

"""Support for running against a PostgreSQL build that uses AddressSanitizer.

See "Running with AddressSanitizer" in src/test/pytest/README.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
from collections.abc import Iterator

import pytest

# ASAN kills the process right after writing its messages, so they'd be lost
# in pytest's capture. Keep a copy of fd 2, which C code writes to directly,
# from before pytest starts capturing it.
_STDERR_FD = 2
_real_stderr = os.dup(_STDERR_FD)


def _send_asan_reports_to_real_stderr() -> bool:
    """Returns whether this process has an ASAN runtime."""
    try:
        set_report_fd = ctypes.CDLL(None).__sanitizer_set_report_fd
    except (AttributeError, OSError, TypeError):
        return False  # No ASAN runtime, or no way to look it up (Windows)
    set_report_fd.argtypes = [ctypes.c_void_p]
    set_report_fd(_real_stderr)
    return True


_has_asan_runtime = _send_asan_reports_to_real_stderr()


def check_preload() -> None:
    """Fail clearly when the runtime that preload-asan preloaded got lost,
    as it does with macOS framework builds of Python."""
    preloaded = os.environ.get("PG_PRELOADED_ASAN")
    if preloaded and not _has_asan_runtime:
        raise pytest.UsageError(
            f"ASAN runtime {preloaded} was preloaded but isn't loaded, "
            "probably because this is a macOS framework build of Python. "
            "See src/test/pytest/README."
        )


@contextlib.contextmanager
def real_stderr() -> Iterator[None]:
    """Point fd 2 at the real stderr instead of pytest's capture."""
    captured_stderr = os.dup(_STDERR_FD)
    os.dup2(_real_stderr, _STDERR_FD)
    try:
        yield
    finally:
        os.dup2(captured_stderr, _STDERR_FD)
        os.close(captured_stderr)
