"""Optional one-shot fold probe. Only this unit can load the EC module."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time

from ..hardware import boot_switch, firmware, sysfs

_LOG = logging.getLogger(__name__)


def _kmod(command: str, *args: str) -> str:
    # Both merged and split /usr layouts are in use. Never use a caller's PATH.
    return subprocess.check_output(
        [command, *args], text=True, stdin=subprocess.DEVNULL, timeout=2,
        env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'},
    )


def _switch_absent(root: Path) -> bool:
    # Check all switch capabilities, including devices excluded by a profile.
    # Never open event nodes in the module-loading process.
    for entry in (root / 'class/input').iterdir():
        if entry.name.startswith('event'):
            bits = sysfs.read_bitmap((entry / 'device/capabilities/sw').read_text())
            if bits & (1 << sysfs.SW_TABLET_MODE):
                return False
    return True


def _read_ec(root: Path) -> bool:
    module = root / 'module/ec_sys'
    loaded = False
    if not module.exists():
        # Refuse custom commands, write support, extra modules and blacklists.
        options = ('--use-blacklist', '--first-time', 'ec_sys')
        plan = _kmod('modprobe', '--dry-run', '--verbose', *options).split()
        if (len(plan) != 2 or plan[0] != 'insmod'
                or not re.fullmatch(r'/\S+/kernel/drivers/acpi/ec_sys\.ko(?:\.xz|\.gz|\.zst)?', plan[1])):
            raise OSError("unexpected or unavailable ec_sys module")
        _kmod('modprobe', *options)
        loaded = True
    try:
        if (module / 'parameters/write_support').read_text().strip() != 'N':
            raise PermissionError("ec_sys write support enabled")
        fd = os.open(root / 'kernel/debug/ec/ec0/io', os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if os.fstat(fd).st_mode != stat.S_IFREG | 0o400:
                raise PermissionError("unexpected EC access mode")
            data = os.pread(fd, 1, firmware.EC_OFFSET)
        finally:
            os.close(fd)
        if len(data) != 1 or data == b'\xff':
            raise OSError("invalid EC fold sample")
        return not bool(data[0] & firmware.LAPTOP_BIT)
    finally:
        if loaded:
            _kmod('rmmod', 'ec_sys')


def probe() -> None:
    boot_switch.discard_sample()
    root = boot_switch.SYS
    controllers = [d for d in (root / 'bus/acpi/devices').iterdir() if d.name.startswith('PNP0C09:')]
    if len(controllers) != 1 or not _switch_absent(root):
        return
    ec = (controllers[0] / 'path').read_bytes().strip()
    hid = boot_switch.event_device()
    if hid is None and not (root / 'module/intel_hid').exists():
        # ACPI enumeration can precede the kernel driver's udev load.
        for _ in range(10):
            time.sleep(0.05)
            hid = boot_switch.event_device()
            if hid is not None:
                break
    if hid is None or not firmware.supports_fold(root / 'firmware/acpi/tables', hid.name, ec):
        return
    if not _switch_absent(root) or boot_switch.event_device() != hid:
        return
    # Delay a systemd stop just across the load/read/unload sequence.
    # A cancelled invocation must not leave a sample for the next startup.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        stamp = boot_switch.now_ns()
        folded = _read_ec(root)
        if signal.SIGTERM in signal.sigpending():
            return
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    if _switch_absent(root) and boot_switch.event_device() == hid:
        boot_switch.publish_sample(stamp, folded, hid)


def main() -> None:
    try:
        probe()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _LOG.warning("Startup fold probe unavailable: %s", exc)


if __name__ == '__main__':
    main()
