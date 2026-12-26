"""Replace a config file safely: a backup beside it first, then one atomic step.

``sources add --write`` (``drivecars.onboard``) and the ``bots`` commands (``drivecars.bots``) both change files the
operator keeps by hand. They share the rules here: the old file is kept as ``<name>.bak-<stamp>`` and never overwritten
(a ``-2``, ``-3`` ... is added to the stamp), the new file is written to a temp file in the same folder, flushed to
disk and renamed over the old one, and a failure leaves the old file as it was with no temp file or backup behind.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from itertools import count
from pathlib import Path

BACKUP_INFIX = ".bak-"


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` in one step: a temp file in the same folder, flushed to disk, then renamed over
    it. A failure leaves ``path`` as it was and removes the temp file."""
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".drivecars-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            shutil.copymode(path, temp)
        except OSError:
            pass  # the file keeps the permissions the system gave the temp file
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def save_backup(path: Path, data: bytes, stamp: str) -> Path:
    """Write ``data`` as ``<name>.bak-<stamp>`` beside ``path`` and return that path.

    An earlier backup is never overwritten: when the name is taken, ``-2``, ``-3`` ... is added to the stamp.
    """
    for number in count(1):
        backup = path.with_name(f"{path.name}{BACKUP_INFIX}{stamp}{'' if number == 1 else f'-{number}'}")
        try:
            with backup.open("xb") as out:
                out.write(data)
        except FileExistsError:
            continue
        return backup
    raise AssertionError("unreachable")  # count() never ends; keeps the return type honest


def replace_with_backup(path: Path, data: bytes, stamp: str) -> Path:
    """Write ``data`` over the config file ``path``, keeping what was there as ``<name>.bak-<stamp>`` beside it.

    The backup is created first and never overwrites an earlier one (a ``-2``, ``-3`` ... is added to the stamp);
    then the file is replaced atomically. Returns the backup's path. Raises OSError, with ``path`` unchanged and no
    backup left behind, when it cannot do both.
    """
    backup = save_backup(path, path.read_bytes(), stamp)
    try:
        atomic_write(path, data)
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup
