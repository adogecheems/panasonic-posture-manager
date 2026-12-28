"""Platform-neutral durable display-ownership journal storage.

The journal records what was changed on the user session before the change is
made.  If the adapter crashes, restarts or the session is killed, the next
startup can restore the previous rotation/lock from this file.  Two
properties matter:

* the write is atomic and durable (temporary file, fsync file and directory,
  private permissions where supported, ``os.replace``);
* a corrupt or schema-invalid journal is treated as absent only after it has
  been renamed to ``<name>.corrupt-<ts>``. Storage failures propagate so an
  unreadable or unisolated record cannot be replaced by new ownership.

Platform packages choose the default location and instantiate this store with
an explicit path.  This module deliberately has no platform-default path.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from .._storage import clear_journal, quarantine, save_journal
from .journal_schema import (
    JOURNAL_VERSION as JOURNAL_VERSION,
    BACKEND_SPEC_FIELDS as BACKEND_SPEC_FIELDS,
    validate as _validate,
)

log = logging.getLogger(__name__)

JOURNAL_NAME = "display.json"


class Journal:
    """Read/write the display journal at *path*.  Pure standard library."""

    def __init__(self, path: str | os.PathLike[str], clock=time.time):
        self.path = Path(path)
        self._clock = clock

    def load(self) -> dict | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            return _validate(json.loads(raw))
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError) as error:
            target = quarantine(self.path, int(self._clock()))
            log.warning("invalid display journal %s (%s), moved to %s", self.path, error, target)
            return None

    def save(self, document: dict) -> None:
        save_journal(self.path, _validate(document))

    def clear(self) -> None:
        clear_journal(self.path)


__all__ = ["JOURNAL_NAME", "JOURNAL_VERSION", "Journal"]
