"""Atomic crash-recovery journal for the convertible-slate notification lease."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import time

from ..._storage import clear_journal, quarantine as quarantine_file, save_journal

VERSION = 1
MAX_JOURNAL_BYTES = 4096
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlateLease:
    original: bool
    desired: bool


class SlateJournal:
    """Persist the startup slate value before changing the GPIO indicator."""

    def __init__(self, path: str | os.PathLike[str], clock=time.time) -> None:
        self.path = Path(path)
        self._clock = clock

    def load(self, *, quarantine: bool = True) -> SlateLease | None:
        try:
            with self.path.open('rb') as stream:
                raw = stream.read(MAX_JOURNAL_BYTES + 1)
            if len(raw) > MAX_JOURNAL_BYTES:
                raise ValueError('slate journal exceeds the size limit')
            document = json.loads(raw.decode('utf-8'))
            if not isinstance(document, dict) or set(document) != {
                    'version', 'original', 'desired'}:
                raise ValueError('unexpected slate journal fields')
            if type(document['version']) is not int or document['version'] != VERSION:
                raise ValueError(f"unsupported slate journal version {document['version']!r}")
            original, desired = document['original'], document['desired']
            if type(original) is not bool or type(desired) is not bool:
                raise ValueError('slate journal states must be booleans')
            return SlateLease(original, desired)
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError) as error:
            if quarantine:
                target = quarantine_file(self.path, int(self._clock()))
                log.warning('invalid slate journal %s (%s), moved to %s', self.path, error, target)
            return None

    def save(self, original: bool, desired: bool) -> None:
        if type(original) is not bool or type(desired) is not bool:
            raise ValueError('slate journal states must be booleans')
        save_journal(self.path, {'version': VERSION, 'original': original, 'desired': desired})

    def clear(self) -> None:
        clear_journal(self.path)


def lease_path(display_journal_path: str | os.PathLike[str]) -> Path:
    display = Path(display_journal_path)
    return display.with_name(f'{display.stem}-slate{display.suffix}')


__all__ = ['SlateJournal', 'SlateLease', 'VERSION', 'lease_path']
