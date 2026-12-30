"""Work on the data directories done when the server starts."""

from __future__ import annotations

import logging
import os
import shutil
import time
from collections.abc import Iterable
from pathlib import Path

from fast_sandbox.core.paths import TEMP_PREFIX
from fast_sandbox.services.replace import kept_name, original_name

log = logging.getLogger(__name__)


def _restore(directory: str, aside: str) -> None:
    """A folder was set aside for a replacement that never finished: give it back."""
    name = original_name(aside)
    target = os.path.join(directory, name)
    if os.path.lexists(target):
        target = os.path.join(directory, kept_name(name))
    try:
        os.rename(os.path.join(directory, aside), target)
    except OSError as error:
        log.warning("cannot restore %s: %s", target, error)


def remove_stale_uploads(roots: Iterable[Path]) -> None:
    """Temporary files and folders left behind by a killed process."""
    cutoff = time.time() - 3600
    for root in roots:
        for directory, folders, files in os.walk(root):
            for name in [n for n in folders if original_name(n)]:
                folders.remove(name)  # not walked: it moves
                _restore(directory, name)
            for name in [*folders, *files]:
                path = os.path.join(directory, name)
                if not name.startswith(TEMP_PREFIX):
                    continue
                # Tenants control these trees. A file that cannot be removed must not stop the
                # server from starting.
                try:
                    if os.lstat(path).st_mtime >= cutoff:
                        continue
                    if name in folders and not os.path.islink(path):
                        shutil.rmtree(path, ignore_errors=True)
                        folders.remove(name)
                    else:
                        os.unlink(path)
                except OSError as error:
                    log.warning("cannot remove the stale upload %s: %s", path, error)
