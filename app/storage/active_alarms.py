"""The alarms last stored as active, kept across restarts.

A dashboard shows the last value stored, so an alarm that ends while its detector is out of
contact has to be stored as ended. Its end is known only by remembering that it was active, also
when the collector was restarted in between.
"""

import json
import logging
import os
from collections.abc import Collection, Set
from pathlib import Path

logger = logging.getLogger(__name__)

MOST_REMEMBERED = 1000


class ActiveAlarms:
    """The names of the active alarms by device id, in a file in the output directory."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._names: dict[str, set[str]] = {}
        self._unsaved = False
        self._warned = False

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

    def add(self, active: dict[str, set[str]]) -> None:
        for device_id, names in active.items():
            self._set(device_id, self.of(device_id) | names)

    def end(self, ended: dict[str, set[str]]) -> None:
        for device_id, names in ended.items():
            self._set(device_id, self.of(device_id) - names)

    def forget_others(self, present: Collection[str], *, complete: bool) -> None:
        """Drop the devices that have left the account.

        An incomplete answer does not say which those are, so they are kept until there are more
        than any account holds.
        """
        if complete or len(self._names) > MOST_REMEMBERED:
            for device_id in self._names.keys() - set(present):
                self._set(device_id, frozenset())

    def _set(self, device_id: str, names: Set[str]) -> None:
        if names == self.of(device_id):
            return
        self._unsaved = True
        if names:
            self._names[device_id] = set(names)
        else:
            del self._names[device_id]

    def save(self) -> None:
        """Write what has changed since the last save that worked.

        Beside the file's place and then renamed, so a crash leaves a whole one.
        """
        if not self._unsaved:
            return
        beside = self._path.with_name(f"{self._path.name}.new")
        content = json.dumps({k: sorted(v) for k, v in self._names.items()})
        # swallowed-exceptions: the process keeps them in memory and tries again on the next
        # cycle; only a restart before that forgets them. (added 2026-12-31)
        try:
            beside.write_text(content)
            os.replace(beside, self._path)
            self._unsaved = self._warned = False
        except OSError as e:
            if not self._warned:
                logger.warning("Active alarms not saved to %s: %s", self._path, e)
            self._warned = True
