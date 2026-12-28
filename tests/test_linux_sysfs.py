"""Tests for panasonic_posture.linux.hardware.sysfs.

Capability bitmap fixtures are copied from a real CF-QV8 kernel (space
separated 64-bit words, most significant word first) so the parser is tested
against the kernel format rather than an invented one.
"""

import errno
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.hardware import sysfs
from panasonic_posture.model import HardwareStatus
from panasonic_posture.linux.contracts.protocol import RELAY_VIRTUAL_NAME, RELAY_VIRTUAL_PHYS

# Real `capabilities/key` fixtures.
KEYBOARD_KEY_BITMAP = (
    "402000007 ff803078f800d001 feffffdfffcfffff fffffffffffffffe"
)

CAPABILITY_NAMES = ("ev", "key", "rel", "abs", "msc", "sw", "led", "snd", "ff")


def write_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n", encoding="utf-8")


def make_input(root, event, name, *, phys="", capabilities=None, properties="0",
               bustype="0019", vendor="0000", product="0000", raw_name=None):
    device = Path(root) / event / "device"
    device.mkdir(parents=True, exist_ok=True)
    if raw_name is not None:
        (device / "name").write_bytes(raw_name)
    else:
        write_text(device / "name", name)
    write_text(device / "phys", phys)
    write_text(device / "id" / "bustype", bustype)
    write_text(device / "id" / "vendor", vendor)
    write_text(device / "id" / "product", product)
    write_text(device / "properties", properties)
    values = dict.fromkeys(CAPABILITY_NAMES, "0")
    values["ev"] = "21"
    values.update(capabilities or {})
    for capability, value in values.items():
        if value is None:
            continue
        write_text(device / "capabilities" / capability, value)
    return device


def switch_capabilities(**overrides):
    values = {"ev": "21", "key": "0", "sw": "2"}
    values.update(overrides)
    return values


class FakeDevices:
    """Fake /dev/input opener + ioctl implementation for query_switch tests."""

    def __init__(self, devices):
        self.devices = devices
        self.opened = {}
        self.next_fd = 9000

    def open(self, path):
        event = Path(path).name
        entry = self.devices.get(event)
        if entry is None:
            raise FileNotFoundError(path)
        failure = entry.get("open_error")
        if failure is not None:
            raise failure
        descriptor = self.next_fd
        self.next_fd += 1
        self.opened[descriptor] = dict(entry, event=event)
        return descriptor

    def ioctl(self, descriptor, request, buffer, mutate):
        entry = self.opened[descriptor]
        if request == sysfs.EVIOCGNAME:
            raw = entry["name"].encode("utf-8") + b"\0"
            buffer[: len(raw)] = raw
            return 0
        if request == sysfs.EVIOCGPHYS:
            failure = entry.get("phys_error")
            if failure is not None:
                raise failure
            raw = entry.get("phys", "").encode("utf-8") + b"\0"
            buffer[: len(raw)] = raw
            return 0
        if request == sysfs.EVIOCGSW:
            failure = entry.get("state_error")
            if failure is not None:
                raise failure
            if entry.get("state"):
                buffer[0] |= 1 << sysfs.SW_TABLET_MODE
            return 0
        raise AssertionError(f"unexpected ioctl request {request:#x}")


class BitmapTests(unittest.TestCase):
    def test_keyboard_capabilities_from_event_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / "event0"
            event.mkdir()
            with self.assertRaises(OSError):
                sysfs.read_capabilities(event)
            write_text(event / "device" / "capabilities" / "key", KEYBOARD_KEY_BITMAP)
            value = sysfs.read_capabilities(event)["key"]
        expected = (
            (0x402000007 << 192)
            | (0xFF803078F800D001 << 128)
            | (0xFEFFFFDFFFCFFFFF << 64)
            | 0xFFFFFFFFFFFFFFFE
        )
        self.assertEqual(value, expected)
        self.assertTrue(value & (1 << sysfs.KEY_A))
        self.assertTrue(value & (1 << sysfs.KEY_Z))
        self.assertFalse(value & 1)  # KEY_RESERVED is never set

    def test_invalid_words_are_rejected(self):
        too_wide = "1" * (sysfs.WORD_BITS // 4 + 1)
        for text in ("", "   ", "\n", "zz", "12gg", "-1", "1 2 3 4 x", too_wide):
            with self.subTest(text=text), self.assertRaises(ValueError):
                sysfs.read_bitmap(text)


class InputDevicesTests(unittest.TestCase):
    def test_sysfs_listing_parses_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_input(
                tmp,
                "event2",
                "AT Translated Set 2 keyboard",
                phys="isa0060/serio0/input0",
                capabilities={"ev": "120013", "key": KEYBOARD_KEY_BITMAP},
            )
            make_input(
                tmp,
                "event9",
                "Synaptics TM3562-001",
                phys="i2c-SYNA8001:00",
                capabilities={"ev": "b", "abs": "20000000000000",
                              "key": "e520 30000 0 0 0 0"},
                properties="5",
            )
            make_input(
                tmp,
                "event99",
                RELAY_VIRTUAL_NAME,
                phys=RELAY_VIRTUAL_PHYS,
                capabilities=switch_capabilities(),
            )
            devices = {entry["name"]: entry for entry in sysfs.input_devices(tmp)}
        self.assertIn("AT Translated Set 2 keyboard", devices)
        keyboard = devices["AT Translated Set 2 keyboard"]
        self.assertTrue(keyboard["features"]["keyboard_keys"])
        self.assertFalse(keyboard["features"]["external_bus"])
        self.assertFalse(keyboard["virtual"])
        self.assertIn("key", keyboard["capabilities"])
        self.assertGreater(keyboard["keys"], 0)
        self.assertEqual(keyboard["switches"], 0)
        self.assertEqual(keyboard["props"], 0)
        self.assertTrue(devices[RELAY_VIRTUAL_NAME]["virtual"])
        touchpad = devices["Synaptics TM3562-001"]
        self.assertTrue(touchpad["features"]["multitouch"])
        self.assertFalse(touchpad["features"]["direct"])

    def test_invalid_utf8_device_name_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_input(tmp, "event0", "x", raw_name=b"Bad\xffName\n")
            devices = sysfs.input_devices(tmp)
        self.assertEqual(len(devices), 1)
        self.assertIn("\ufffd", devices[0]["name"])


class QuerySwitchTests(unittest.TestCase):
    PHYS = "PNP0C50/input0"

    def query(self, sysfs_dir, devices, **kwargs):
        dev_root = Path(sysfs_dir) / "dev"
        dev_root.mkdir(exist_ok=True)
        fake = FakeDevices(devices)
        return sysfs.query_switch(
            kwargs.pop("switch_name", None),
            sysfs_root=sysfs_dir,
            dev_root=dev_root,
            open_device=fake.open,
            ioctl_device=fake.ioctl,
            **kwargs,
        )

    def test_one_readable_switch_does_not_hide_a_failed_second_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            for event in ("event0", "event1"):
                make_input(tmp, event, event, capabilities=switch_capabilities())
            result = self.query(tmp, {
                "event0": {"name": "event0", "state": False},
                "event1": {"name": "event1", "state_error": OSError(errno.EIO, "io error")},
            })
        self.assertEqual(result, (None, HardwareStatus.READ_ERROR))

    def test_missing_phys_attribute_is_not_a_read_error(self):
        # Intel HID switches has no `phys`; EVIOCGPHYS returns ENOENT.  This
        # must not be mistaken for "the /dev node is missing".
        with tempfile.TemporaryDirectory() as tmp:
            make_input(tmp, "event0", "Intel HID switches",
                       capabilities=switch_capabilities())
            state, status = self.query(
                tmp,
                {"event0": {"name": "Intel HID switches",
                            "phys_error": FileNotFoundError(
                                errno.ENOENT, "no phys"),
                            "state": False}},
            )
        self.assertIs(state, False)
        self.assertIs(status, HardwareStatus.OK)

    def test_only_a_unique_physical_match_can_report_a_fold(self):
        for sources, preferred, expected in (
            ((), None, (False, HardwareStatus.ABSENT)),
            ((RELAY_VIRTUAL_NAME,), None, (False, HardwareStatus.ABSENT)),
            (("other", RELAY_VIRTUAL_NAME), None, (False, HardwareStatus.OK)),
            (("physical", "other"), None, (None, HardwareStatus.AMBIGUOUS)),
            (("physical", "other"), "physical", (True, HardwareStatus.OK)),
        ):
            with self.subTest(sources=sources, preferred=preferred), tempfile.TemporaryDirectory() as root:
                devices = {}
                for i, name in enumerate(sources):
                    event = f"event{i}"
                    phys = RELAY_VIRTUAL_PHYS if name == RELAY_VIRTUAL_NAME else self.PHYS
                    make_input(root, event, name, phys=phys, capabilities=switch_capabilities())
                    devices[event] = {"name": name, "phys": phys, "state": name != "other"}
                self.assertEqual(self.query(root, devices, switch_name=preferred), expected)

    def test_switch_device_errors_never_report_laptop(self):
        name = "Intel HID switches"
        for case, entry, expected in (
            ("permission", {"name": name, "open_error": PermissionError(errno.EACCES, "denied")},
             HardwareStatus.PERMISSION),
            ("ioctl", {"name": name, "state_error": OSError(errno.EIO, "io error")},
             HardwareStatus.READ_ERROR),
            ("identity", {"name": "recycled device", "state": True}, HardwareStatus.READ_ERROR),
            ("missing node", None, HardwareStatus.READ_ERROR),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                make_input(tmp, "event0", name, capabilities=switch_capabilities())
                state, status = self.query(tmp, {"event0": entry} if entry else {})
                self.assertIsNone(state)
                self.assertIs(status, expected)

    def test_unverifiable_switch_capabilities_fail_closed(self):
        # A missing bitmap cannot prove that the device has no keys.
        for field in ("ev", "key"):
            for value in (None, "not-hex"):
                with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                    caps = switch_capabilities(**{field: value})
                    make_input(tmp, "event0", "Intel HID switches", capabilities=caps)
                    state, status = self.query(
                        tmp, {"event0": {"name": "Intel HID switches", "state": True}}
                    )
                    self.assertIsNone(state)
                    self.assertIs(status, HardwareStatus.READ_ERROR)

    def test_only_dedicated_switches_are_candidates(self):
        # Match the relay even if EV_KEY is declared with an empty key bitmap.
        for name, overrides in (
            ("Intel HID switches", {"key": "1"}),
            ("Intel HID switches", {"ev": "22"}),
            ("Lid Switch", {"sw": "3"}),
        ):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as tmp:
                make_input(tmp, "event0", name, capabilities=switch_capabilities(**overrides))
                state, status = self.query(tmp, {"event0": {"name": name, "state": True}})
                self.assertIs(state, False)
                self.assertIs(status, HardwareStatus.ABSENT)

    def test_unreadable_ev_capability_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_input(tmp, "event0", "Intel HID switches",
                                capabilities=switch_capabilities())
            (device / "capabilities" / "ev").chmod(0o000)
            state, status = self.query(
                tmp, {"event0": {"name": "Intel HID switches", "state": True}}
            )
        self.assertIsNone(state)
        self.assertIs(status, HardwareStatus.PERMISSION)


class ProbeSummaryTests(unittest.TestCase):
    """The read-only probe must not count the relay's own output as hardware."""

    def test_help_explains_the_read_only_report_without_probing(self):
        from panasonic_posture.linux.hardware import probe

        with (
            mock.patch.object(probe, "probe") as collect,
            mock.patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(probe.main(["--help"]), 0)
        collect.assert_not_called()
        self.assertIn("read-only JSON report", output.getvalue())
        self.assertIn("--probe", output.getvalue())

    def test_summary_excludes_the_relays_own_virtual_switch(self):
        from panasonic_posture.linux.hardware import probe as hardware_probe

        with tempfile.TemporaryDirectory() as tmp:
            make_input(tmp, "event0", "Intel HID switches",
                       phys="PNP0C50/input0", capabilities=switch_capabilities())
            make_input(tmp, "event5", RELAY_VIRTUAL_NAME,
                       phys=RELAY_VIRTUAL_PHYS,
                       capabilities=switch_capabilities())
            report = hardware_probe.probe(
                dmi=("Panasonic Corporation", "CFQV8"),
                profile_dirs=[],
                sysfs_root=tmp,
                iio_root=Path(tmp) / "iio",
            )
        self.assertTrue(report["read_only"])
        self.assertEqual(report["version"], 2)
        self.assertEqual(report["profile"]["support_tier"], "compatible")
        self.assertTrue(report["profile"]["supported"])
        self.assertNotIn("panasonic", report["profile"])
        self.assertEqual(report["profile"]["search_order"], [])
        self.assertEqual(report["summary"]["input_count"], 2)
        # Without the virtual-device filter this would be 2.
        self.assertEqual(report["summary"]["tablet_switch_candidates"], 1)
        self.assertEqual(report["summary"]["iio_count"], 0)


class SwitchReaderCachingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.clock = 100.0
        self.devices = {}

    def add_switch(self, state: bool = False) -> None:
        make_input(
            self.root,
            "event0",
            "Intel HID switches",
            capabilities=switch_capabilities(),
        )
        self.devices["event0"] = {"name": "Intel HID switches", "state": state}

    def reader(self, rescan_seconds: float = 1.0):
        fake = FakeDevices(self.devices)
        return sysfs.SwitchReader(
            "Intel HID switches",
            sysfs_root=self.root,
            dev_root=Path("/unused"),
            open_device=fake.open,
            ioctl_device=fake.ioctl,
            rescan_seconds=rescan_seconds,
            monotonic=lambda: self.clock,
        ), fake

    def test_cached_switch_still_reads_the_latest_state(self):
        self.add_switch(state=False)
        reader, _ = self.reader()
        self.assertEqual(reader.read(), (False, HardwareStatus.OK))
        self.devices["event0"]["state"] = True
        self.clock += 0.1
        self.assertEqual(reader.read(), (True, HardwareStatus.OK))

    def test_first_fold_interrupts_cached_absence_without_trusting_new_nodes(self):
        reader, fake = self.reader()
        self.assertEqual(reader.read(), (False, HardwareStatus.ABSENT))
        make_input(self.root, "event5", RELAY_VIRTUAL_NAME, phys=RELAY_VIRTUAL_PHYS,
                   capabilities=switch_capabilities())
        self.clock += 0.1
        self.assertEqual(reader.read(), (False, HardwareStatus.ABSENT))
        self.assertFalse(fake.opened)
        self.add_switch(state=True)
        self.clock += 0.1
        self.assertEqual(reader.read(), (True, HardwareStatus.OK))
        self.assertEqual(reader.candidate, "event0")

    def test_late_ambiguous_switches_do_not_confirm_a_fold(self):
        reader, _ = self.reader()
        self.assertEqual(reader.read(), (False, HardwareStatus.ABSENT))
        self.add_switch(state=True)
        make_input(self.root, "event1", "Intel HID switches",
                   capabilities=switch_capabilities())
        self.devices["event1"] = dict(self.devices["event0"])
        self.clock += 0.1
        self.assertEqual(reader.read(), (None, HardwareStatus.AMBIGUOUS))
        self.assertIsNone(reader.candidate)

    def test_failed_cached_read_invalidates_candidate(self) -> None:
        self.add_switch(state=False)
        reader, fake = self.reader()
        self.assertEqual(reader.read(), (False, HardwareStatus.OK))
        fake.devices["event0"]["open_error"] = FileNotFoundError("gone")
        self.clock += 0.1
        self.assertEqual(reader.read(), (None, HardwareStatus.READ_ERROR))
        self.assertIsNone(reader.candidate)
        # The very next poll rediscovers instead of returning stale ON/OFF.
        fake.devices["event0"].pop("open_error")
        self.devices["event0"]["state"] = True
        self.clock += 0.1
        self.assertEqual(reader.read(), (True, HardwareStatus.OK))

    def test_invalidate_forces_rediscovery_after_suspend(self) -> None:
        self.add_switch(state=False)
        reader, _fake = self.reader(rescan_seconds=10.0)
        self.assertEqual(reader.read(), (False, HardwareStatus.OK))
        reader.invalidate()
        self.assertIsNone(reader.candidate)
        self.devices["event0"]["state"] = True
        self.clock += 0.1
        self.assertEqual(reader.read(), (True, HardwareStatus.OK))


if __name__ == "__main__":
    unittest.main()
