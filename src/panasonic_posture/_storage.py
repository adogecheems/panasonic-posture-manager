"""Durable writes and corruption isolation for settings and recovery journals."""

import json
import logging
import os
import tempfile
from pathlib import Path

_LOG = logging.getLogger(__name__)


def _sync_directory(directory: Path) -> None:
    """Persist a rename or deletion where directory fsync is supported."""
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def write_atomic(path: Path, text: str) -> None:
    """Replace a file in an existing directory only after flushing its contents."""
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.tmp-", delete=False
    )
    try:
        with stream:
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
    except BaseException:
        # Report the failed write even if the filesystem also refuses cleanup.
        try:
            Path(stream.name).unlink(missing_ok=True)
        except OSError as error:
            _LOG.warning("cannot remove temporary file %s: %s", stream.name, error)
        raise
    _sync_directory(path.parent)


def save_journal(path: Path, document: dict) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        directory.chmod(0o700)
    except OSError:
        # Some filesystems do not support POSIX directory permissions.
        pass
    write_atomic(path, json.dumps(document, ensure_ascii=False, separators=(",", ":")))


def clear_journal(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as error:
        _LOG.warning("cannot remove journal %s: %s", path, error)
        raise
    _sync_directory(path.parent)


def quarantine(path: Path, stamp: str | int) -> Path:
    """Keep earlier corrupt files even when their timestamps coincide."""
    base = f"{path.name}.corrupt-{stamp}"
    target = path.with_name(base)
    counter = 0
    while target.exists():
        counter += 1
        target = path.with_name(f"{base}-{counter}")
    return path.replace(target)
