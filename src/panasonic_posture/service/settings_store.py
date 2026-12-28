"""Persistent service settings with atomic, crash-safe writes.

Settings use mode 0600 on Unix and inherited directory ACLs on Windows.
Invalid files are quarantined before defaults can replace them.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Callable

from .._storage import quarantine, write_atomic
from .settings_schema import SETTINGS_VERSION as SETTINGS_VERSION, encode_settings, parse_settings
from .ports import Settings as Settings

LOG = logging.getLogger(__name__)


class SettingsStore:
    """Load and store :class:`Settings` at ``path``.

    The store never raises on load: unreadable or invalid files are logged and
    replaced by defaults in memory. If the original could not be read or
    isolated, writes stay blocked until a successful load. ``save`` may raise
    :class:`OSError` so callers can roll back an in-memory change and report
    a stable error code.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        time_source: Callable[[], float] = time.time,
        logger: logging.Logger = LOG,
    ) -> None:
        self.path = Path(path)
        self._time = time_source
        self._log = logger
        self._write_blocked = False

    def load(self) -> Settings:
        self._write_blocked = True
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            self._write_blocked = False
            return Settings()
        except OSError as error:
            self._log.warning("cannot read settings %s: %s", self.path, error)
            return Settings()
        try:
            settings = parse_settings(json.loads(raw.decode("utf-8")))
        except (ValueError, RecursionError) as error:
            self._quarantine(str(error))
            return Settings()
        self._write_blocked = False
        return settings

    def save(self, settings: Settings) -> None:
        """Atomically replace the settings file with ``settings``."""
        if self._write_blocked:
            raise OSError("cannot replace unreadable or unisolated settings")
        text = json.dumps(encode_settings(settings), ensure_ascii=False)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(self.path, text + "\n")

    def _quarantine(self, reason: str) -> None:
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(self._time()))
        try:
            target = quarantine(self.path, stamp)
        except OSError as error:
            self._log.error("cannot quarantine corrupt settings %s: %s", self.path, error)
            return
        self._write_blocked = False
        self._log.warning(
            "quarantined corrupt settings %s -> %s (%s)", self.path, target, reason
        )
