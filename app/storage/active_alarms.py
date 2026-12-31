"""The alarms last stored as active, kept across restarts.

A dashboard shows the last value stored, so an alarm that ends while its detector is out of
contact has to be stored as ended. Its end is known only by remembering that it was active, also
when the collector was restarted in between.
"""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


class ActiveAlarms:
    """The names of the active alarms by device id, in a file in the output directory."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._names: dict[str, set[str]] = {}

    def load(self) -> None:
        """Read what the previous process left. A file that cannot be read says nothing."""
        try:
            stored = json.loads(self._path.read_text())
            self._names = {
                str(device_id): {str(name) for name in names}
                for device_id, names in stored.items()
            }
        except FileNotFoundError:
            return
        # swallowed-exceptions: without the file an alarm that ended during the restart stays
        # shown until its detector is back; that must not stop the readings. (added 2026-12-31)
        except (AttributeError, OSError, RecursionError, TypeError, ValueError) as e:
            logger.warning(
                "%s is unreadable and ignored: %s", self._path, type(e).__name__
            )

    def of(self, device_id: object) -> frozenset[str]:
        return frozenset(self._names.get(str(device_id), ()))

    def replace(self, names: dict[str, set[str]]) -> bool:
        """Set the active alarms of the given devices; return whether anything changed."""
        updated = {k: v for k, v in {**self._names, **names}.items() if v}
        changed = updated != self._names
        self._names = updated
        return changed

    def save(self) -> None:
        """Write the file beside its place and rename it, so a crash leaves a whole one."""
        beside = self._path.with_name(f"{self._path.name}.new")
        content = json.dumps({k: sorted(v) for k, v in self._names.items()})
        # swallowed-exceptions: the process keeps them in memory; only a restart forgets
        # them. The heartbeat, in the same directory, reports it unhealthy. (added 2026-12-31)
        try:
            beside.write_text(content)
            os.replace(beside, self._path)
        except OSError as e:
            logger.warning("Active alarms not saved to %s: %s", self._path, e)
