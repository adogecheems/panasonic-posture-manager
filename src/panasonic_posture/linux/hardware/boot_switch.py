"""One-use physical sample passed from the isolated boot helper to the daemon."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import stat
import struct
import time

SYS = Path('/sys')
RUNTIME = Path('/run/panasonic-posture-manager-fold')
OWNER = 0
_SAMPLE = struct.Struct('<QB')
_MAX_AGE_NS = 5_000_000_000
_LOG = logging.getLogger(__name__)


def now_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


@dataclass(frozen=True)
class EventSource:
    """Match the driver instance and full ACPI path, not just the AML leaf."""

    name: bytes
    identity: bytes


def event_device() -> EventSource | None:
    """Only an active, unique, first-event Intel HID source can take over."""
    try:
        mode = SYS / 'module/intel_hid/parameters/enable_sw_tablet_mode'
        if mode.read_text().strip() != '1':
            return None
        driver = SYS / 'bus/platform/drivers/intel-hid'
        device, = (entry for entry in driver.iterdir() if ':' in entry.name)
        path = (device / 'firmware_node/path').read_bytes().strip()
        leaf = path.split(b'.')[-1]
        if not re.fullmatch(rb'[A-Z_][A-Z0-9_]{3}', leaf):
            return None
        return EventSource(leaf, os.fsencode(device.name) + b'\0' + path)
    except (OSError, ValueError):
        return None


def _sample_path() -> Path:
    info = RUNTIME.lstat()
    if info.st_uid != OWNER or info.st_mode != stat.S_IFDIR | 0o700:
        raise PermissionError("unsafe fold sample directory")
    return RUNTIME / 'sample'


def discard_sample() -> None:
    _sample_path().unlink(missing_ok=True)


def publish_sample(stamp: int, folded: bool, source: EventSource) -> None:
    # The daemon starts after the helper exits. A short write or interrupted
    # start cannot be decoded as a complete sample.
    fd = os.open(_sample_path(), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(_SAMPLE.pack(stamp, folded) + source.identity)


def take_boot_sample(source: EventSource | None = None) -> bool | None:
    try:
        path = _sample_path()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            path.unlink()
            if (info.st_uid != OWNER or info.st_nlink != 1
                    or info.st_mode != stat.S_IFREG | 0o600):
                return None
            stamp, folded = _SAMPLE.unpack(stream.read(_SAMPLE.size))
            source = source or event_device()
            if source is None or stream.read(len(source.identity) + 1) != source.identity:
                return None
            if folded in (0, 1) and 0 <= now_ns() - stamp < _MAX_AGE_NS:
                return bool(folded)
    except FileNotFoundError:
        return None
    except (OSError, struct.error) as exc:
        _LOG.warning("Cannot consume boot fold sample: %s", exc)
    return None
