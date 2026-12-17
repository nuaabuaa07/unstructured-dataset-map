"""Read a directory's filesystem birth time without substituting modification time."""

from __future__ import annotations

import ctypes
import os
import stat
import struct
import sys
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _linux_statx():
    try:
        function = ctypes.CDLL(None, use_errno=True).statx
    except (AttributeError, OSError):
        return None
    function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                         ctypes.c_uint, ctypes.c_void_p)
    function.restype = ctypes.c_int
    return function


def directory_creation_time(path: str | Path) -> float | None:
    """Return Unix seconds, or None when the filesystem cannot report birth time."""
    if sys.platform != 'linux':
        try:
            info = os.stat(path)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        birthtime = getattr(info, 'st_birthtime', None)
        return float(birthtime) if birthtime is not None else None
    function = _linux_statx()
    if function is None:
        return None
    buffer = ctypes.create_string_buffer(256)
    # Linux statx: stx_mask at 0, stx_mode at 28, stx_btime at 80.
    if function(-100, os.fsencode(path), 0, 0x0801, buffer) != 0:
        return None
    if not (struct.unpack_from('=I', buffer, 0)[0] & 0x0800):
        return None
    if not stat.S_ISDIR(struct.unpack_from('=H', buffer, 28)[0]):
        return None
    seconds, nanoseconds = struct.unpack_from('=qI', buffer, 80)
    return seconds + nanoseconds / 1_000_000_000 if seconds > 0 else None
