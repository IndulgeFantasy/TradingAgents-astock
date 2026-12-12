"""Cross-process-safe atomic file writes.

Several caches are shared by multi-process evaluation runs (F10 snapshots,
qfq bars, rendered text, missing-data tasks).  A fixed ``<name>.tmp`` path
makes two processes write the same temporary file and crash on
``Path.replace`` (Windows ``WinError 32``).  These helpers give every write a
unique temporary name and retry the final replace briefly, because Windows
can also refuse to replace a file another process is reading.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path


def temp_path_for(path: Path) -> Path:
    """Return a process/thread-unique sibling temp path for ``path``."""
    target = Path(path)
    return target.with_name(
        f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )


def replace_with_retry(
    tmp: Path,
    target: Path,
    *,
    attempts: int = 6,
    delay: float = 0.05,
) -> None:
    """``tmp.replace(target)`` with a short retry for Windows share errors."""
    tmp = Path(tmp)
    target = Path(target)
    for attempt in range(max(1, int(attempts))):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(delay * (attempt + 1))


__all__ = ["replace_with_retry", "temp_path_for"]
