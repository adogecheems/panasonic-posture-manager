"""Tests for panasonic_posture.linux.hardware.iio (type parsing, channel order, IO)."""

import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.hardware import iio


def write(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(f"{value}\n", encoding="utf-8")


def make_device(
    root,
    index=0,
    name="accel_3d",
    *,
    types=None,
    indices=None,
    scale="0.5",
    offset="0",
    mount=None,
):
    device = Path(root) / f"iio:device{index}"
    scan = device / "scan_elements"
    scan.mkdir(parents=True, exist_ok=True)
    types = types or {
        "x": "le:s16/16>>0",
        "y": "le:s16/16>>0",
        "z": "le:s16/16>>0",
    }
    for axis in ("x", "y", "z"):
        write(scan / f"in_accel_{axis}_type", types[axis])
        write(scan / f"in_accel_{axis}_en", "0")
        if indices and axis in indices:
            write(scan / f"in_accel_{axis}_index", indices[axis])
    write(scan / "in_timestamp_en", "0")
    write(device / "name", name)
    write(device / "in_accel_scale", scale)
    if offset is not None:
        write(device / "in_accel_offset", offset)
    for attribute, value in (
        ("buffer/length", 1),
        ("buffer/watermark", 1),
        ("buffer/enable", 0),
        ("trigger/current_trigger", ""),
    ):
        write(device / attribute, value)
    if mount is not None:
        write(device / "in_accel_mount_matrix", mount)
    trigger = Path(root) / "trigger0"
    trigger.mkdir(parents=True, exist_ok=True)
    write(trigger / "name", f"{name}-dev{index}")
    return device


class ScanFormatTests(unittest.TestCase):
    def test_invalid_types_are_rejected(self):
        for text in (
            "",
            "le:s32",  # missing storage
            "le:x32/32>>0",  # bad sign
            "le:s32/24>>0",  # unsupported storage
            "le:s65/64>>0",  # more meaningful bits than storage
            "le:s32/32>>1",  # shift does not fit
            "le:s0/16>>0",  # zero bits
            "le:s16/16>>-1",
            "le:s16/16",  # missing shift
            "xle:s16/16>>0",
        ):
            with self.assertRaises(ValueError, msg=repr(text)):
                iio.parse_type(text)

    def test_sample_fields_respect_endianness_shift_and_sign(self):
        for layout, raw, expected in (
            ("be:u32/32>>0", b"\x00\x00\x01\x02", 258),
            ("le:u12/16>>0", b"\x23\xf1", 0x123),
            ("le:s24/32>>8", b"\xef\xcd\xab\xff", 0xFFABCD - 0x1000000),
            ("le:s12/16>>0", b"\xff\x0f", -1),
            ("le:s12/16>>0", b"\xff\x07", 0x7ff),
        ):
            with self.subTest(layout=layout, raw=raw):
                self.assertEqual(iio.decode_sample(raw, (iio.parse_type(layout),)), (expected,))

    def test_duplicate_indices_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp, indices={"x": 0, "y": 0, "z": 1})
            with self.assertRaises(iio.Unavailable):
                iio.scan_plan(device)

    def test_missing_type_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)
            (device / "scan_elements" / "in_accel_z_type").unlink()
            with self.assertRaises(iio.Unavailable):
                iio.scan_plan(device)

    def test_malformed_or_nonfinite_mount_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "in_accel_mount_matrix", "1 2 3 4 5 6 7 8 nan")
            self.assertIsNone(iio.read_iio_mount(tmp))
            write(Path(tmp) / "in_accel_mount_matrix", "1 2 3 4 5 6 7 8 x")
            self.assertIsNone(iio.read_iio_mount(tmp))


class AccelSessionTests(unittest.TestCase):
    def test_queued_scans_publish_only_the_latest_pose(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, name="kxcjk1013", indices={"x": 2, "y": 0, "z": 1})
            reader, writer = os.pipe()
            accel = iio.Accel(threading.Event(), root=tmp, open_device=lambda _: reader)
            with accel, os.fdopen(writer, "wb", buffering=0) as stream:
                # Simulate a full buffer between two reads of the slower manager.
                stream.write(
                    struct.pack("<hhh", 0, 20, 0) * 63 + struct.pack("<hhh", 20, 0, -2)
                )
                samples = iter(accel)
                self.assertEqual(next(samples), (-1.0, 10.0, 0.0))
                stream.write(struct.pack("<hhh", 0, -20, 0))
                self.assertEqual(next(samples), (0.0, 0.0, -10.0))

    def test_incomplete_batch_does_not_publish_a_stale_or_misaligned_scan(self):
        for data in (b"", b"\x01", struct.pack("<hhh", 1, 2, 3) + b"\x00"):
            with self.subTest(size=len(data)), tempfile.TemporaryDirectory() as tmp:
                make_device(tmp)
                reader, writer = os.pipe()
                accel = iio.Accel(threading.Event(), root=tmp, open_device=lambda _: reader)
                with os.fdopen(writer, "wb") as stream:
                    stream.write(data)
                with accel, self.assertRaises(iio.Unavailable):
                    next(iter(accel))

    def test_extra_enabled_scan_channel_cannot_be_mistaken_for_more_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)
            write(device / "scan_elements" / "in_temp_en", 1)
            opener = mock.Mock(side_effect=AssertionError("unexpected device open"))
            accel = iio.Accel(threading.Event(), root=tmp, open_device=opener)
            with self.assertRaises(iio.Unavailable):
                accel.setup()
            self.assertEqual((device / "buffer" / "enable").read_text().strip(), "0")
            self.assertEqual((device / "scan_elements" / "in_temp_en").read_text().strip(), "1")

    def test_iteration_decodes_scans_in_the_mount_frame(self):
        for name, options, mount, data, expected in (
            ("aligned", {"scale": "1", "types": {
                "x": "le:s16/16>>0", "y": "be:s32/32>>0", "z": "le:s16/16>>0",
            }}, None, b"\x01\0\xff\xff\0\0\0\x02\x03\0\xff\xff", (1, 2, 3)),
            ("mount", {"scale": "1"}, (0, -1, 0, 1, 0, 0, 0, 0, 1),
             struct.pack("<hhh", 10, 20, 30), (-20, 10, 30)),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                device = make_device(tmp, **options)
                reader, writer = os.pipe()
                accel = iio.Accel(threading.Event(), mount=mount, root=tmp,
                                  open_device=lambda _: reader)
                with os.fdopen(writer, "wb") as stream:
                    stream.write(data)
                with accel:
                    samples = iter(accel)
                    self.assertEqual(next(samples), expected)
                    samples.close()
                    self.assertEqual((device / "buffer/enable").read_text().strip(), "0")

    def test_setup_rejects_zero_or_non_finite_scale(self):
        for scale in ("0", "-0.0", "nan", "inf"):
            with self.subTest(scale=scale), tempfile.TemporaryDirectory() as tmp:
                make_device(tmp, scale=scale)
                accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
                with self.assertRaises(iio.Unavailable):
                    accel.setup()

    def test_setup_requires_an_idle_buffer_and_readable_restore_values(self):
        for path, value in (
            ("buffer/enable", "1"), ("buffer/enable", "?"), ("buffer/enable", None),
            ("trigger/current_trigger", None), ("../trigger0/name", None),
        ):
            with self.subTest(path=path, value=value), tempfile.TemporaryDirectory() as tmp:
                device = make_device(tmp)
                if value is None:
                    (device / path).unlink()
                else:
                    write(device / path, value)
                opener = mock.Mock()
                accel = iio.Accel(threading.Event(), root=tmp, open_device=opener)
                with mock.patch.object(iio, "_write_text") as update:
                    with self.assertRaises(iio.Unavailable):
                        accel.setup()
                    update.assert_not_called()
                    opener.assert_not_called()

    def test_ambiguous_generic_accelerometers_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, name="kxcjk1013")
            make_device(tmp, index=1, name="bmi160")
            accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
            with self.assertRaisesRegex(iio.Unavailable, "multiple IIO accelerometer"):
                accel.setup()

    def test_only_an_explicit_device_hint_can_resolve_multiple_sensors(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, name="accel_3d")
            chosen = make_device(tmp, index=1, name="panel")
            opener = mock.Mock(side_effect=AssertionError("unexpected device open"))
            with self.assertRaisesRegex(iio.Unavailable, "multiple IIO accelerometer"):
                iio.Accel(threading.Event(), root=tmp, open_device=opener).setup()
            opener.assert_not_called()
            reader, writer = os.pipe()
            with os.fdopen(writer, "wb"), iio.Accel(
                threading.Event(), "panel", root=tmp, open_device=lambda _: reader,
            ) as accel:
                self.assertEqual(accel.device, chosen)

    def test_incomplete_named_device_does_not_hide_the_only_buffer(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / "iio:device0/name", "accel_3d")
            chosen = make_device(tmp, index=1, name="panel")
            reader, writer = os.pipe()
            with os.fdopen(writer, "wb"), iio.Accel(
                threading.Event(), "accel_3d", root=tmp, open_device=lambda _: reader,
            ) as accel:
                self.assertEqual(accel.device, chosen)

    def test_a_non_accelerometer_with_the_same_name_cannot_veto_the_only_sensor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "iio:device0/name", "panel")
            write(root / "iio:device0/in_anglvel_x_raw", 0)
            panel = make_device(tmp, index=1, name="panel")
            for axis in "xyz":
                write(panel / f"in_accel_{axis}_raw", 1)
            for hint in ("", "panel"):
                with self.subTest(hint=hint):
                    self.assertEqual(iio.find_sysfs_accel(root, hint), panel)
                    reader, writer = os.pipe()
                    with os.fdopen(writer, "wb"), iio.Accel(
                        threading.Event(), hint, root=root, open_device=lambda _: reader,
                    ) as accel:
                        self.assertEqual(accel.device, panel)

    def test_an_unreadable_name_cannot_make_another_candidate_a_unique_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in (0, 1):
                panel = make_device(tmp, index=index, name="panel")
                for axis in "xyz":
                    write(panel / f"in_accel_{axis}_raw", 1)
            read = iio._read_text

            def read_name(path):
                if path == panel / "name":
                    raise PermissionError("unreadable identity")
                return read(path)

            with mock.patch.object(iio, "_read_text", read_name), self.assertRaises(OSError):
                iio.find_sysfs_accel(Path(tmp), "panel")

    def test_changing_read_paths_cannot_select_a_different_accelerometer(self):
        for hint in ("panel", "base", "", "missing"):
            with self.subTest(hint=hint), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                panel = root / "iio:device0"
                write(panel / "name", "panel")
                write(panel / "in_accel_scale", 1)
                for axis in "xyz":
                    write(panel / f"in_accel_{axis}_raw", 1)
                base = make_device(root, index=1, name="base")

                if hint == "panel":
                    self.assertEqual(iio.find_sysfs_accel(root, hint), panel)
                else:
                    with self.assertRaises(iio.Unavailable):
                        iio.find_sysfs_accel(root, hint)

                if hint == "base":
                    reader, writer = os.pipe()
                    with os.fdopen(writer, "wb"), iio.Accel(
                        threading.Event(), hint, root=root, open_device=lambda _: reader,
                    ) as accel:
                        self.assertEqual(accel.device, base)
                else:
                    opener = mock.Mock(side_effect=AssertionError("unexpected device open"))
                    accel = iio.Accel(threading.Event(), hint, root=root, open_device=opener)
                    with mock.patch.object(iio, "_write_text") as update, self.assertRaises(iio.Unavailable):
                        accel.setup()
                    update.assert_not_called()
                    opener.assert_not_called()

    def test_unreadable_capabilities_cannot_disambiguate_two_sensors(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocked = make_device(tmp, name="base") / "scan_elements/in_accel_x_type"
            make_device(tmp, index=1, name="panel")
            opener = mock.Mock(side_effect=AssertionError("unexpected device open"))
            original = Path.stat

            def stat(path, *args, **kwargs):
                if path == blocked:
                    raise PermissionError("cannot verify candidate")
                return original(path, *args, **kwargs)

            with mock.patch.object(Path, "stat", stat), self.assertRaisesRegex(
                iio.Unavailable, "cannot verify candidate"
            ):
                iio.Accel(threading.Event(), root=tmp, open_device=opener).setup()
            opener.assert_not_called()

    def test_a_single_sysfs_sensor_does_not_require_buffer_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panel = make_device(root, name="panel")
            for axis in "xyz":
                write(panel / f"in_accel_{axis}_raw", 1)
            blocked = panel / "scan_elements/in_accel_x_type"
            original = Path.stat

            def stat(path, *args, **kwargs):
                if path == blocked:
                    raise PermissionError("buffer unavailable")
                return original(path, *args, **kwargs)

            with mock.patch.object(Path, "stat", stat):
                self.assertEqual(iio.find_sysfs_accel(root, ""), panel)

    def test_ambiguous_devices_raise_unavailable(self):
        # The sysfs fallback already requires exactly one matching device; the
        # IIO path must not silently pick the first of two identical sensors.
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp)
            make_device(tmp, index=1)
            accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
            with self.assertRaisesRegex(iio.Unavailable, "multiple accel_3d"):
                accel.setup()

    def test_setup_failure_restores_sysfs_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)

            def failing_open(_path):
                raise FileNotFoundError("/dev/iio:device0")

            accel = iio.Accel(
                threading.Event(), "accel_3d", root=tmp, open_device=failing_open
            )
            with self.assertRaises(iio.Unavailable):
                accel.setup()
            self.assertEqual((device / "buffer" / "enable").read_text().strip(), "0")
            self.assertEqual(
                (device / "scan_elements" / "in_accel_x_en").read_text().strip(), "0"
            )
            self.assertEqual(
                (device / "trigger" / "current_trigger").read_text().strip(), ""
            )

    def test_failed_enable_does_not_disable_another_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)
            enable = device / "buffer/enable"

            def racing_write(path, value):
                self.assertEqual(enable.read_text().strip(), "0", "write after losing ownership")
                write(path, value)
                if path == enable and value == 1:
                    # Another reader enabled the buffer before our write.
                    raise OSError("buffer busy")

            with mock.patch.object(iio, "_write_text", racing_write):
                with self.assertRaises(iio.Unavailable):
                    iio.Accel(threading.Event(), root=tmp, open_device=mock.Mock()).setup()
            self.assertEqual(enable.read_text().strip(), "1")

    def test_one_failed_restore_does_not_leave_other_channels_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)
            scan = device / "scan_elements"
            write(scan / "in_timestamp_en", 1)
            accel = iio.Accel(threading.Event(), root=tmp,
                              open_device=lambda _: os.open(os.devnull, os.O_RDONLY))
            with accel:
                broken = scan / "in_accel_x_en"
                broken.unlink()
                broken.mkdir()
            for name, expected in (("in_accel_y_en", "0"), ("in_accel_z_en", "0"),
                                   ("in_timestamp_en", "1")):
                self.assertEqual((scan / name).read_text().strip(), expected, name)

    def test_no_samples_timeout_or_stop(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped), tempfile.TemporaryDirectory() as tmp:
                make_device(tmp)
                reader, writer = os.pipe()
                stop = threading.Event()
                accel = iio.Accel(stop, root=tmp, open_device=lambda _: reader)
                with (
                    os.fdopen(writer, "wb"), accel,
                    mock.patch.object(iio, "SAMPLE_WAIT_SECONDS", 0.01),
                    mock.patch.object(iio, "IIO_NO_SAMPLE_SECONDS", 0.0),
                ):
                    if stopped:
                        stop.set()
                        self.assertEqual(list(accel), [])
                    else:
                        with self.assertRaises(iio.Unavailable):
                            next(iter(accel))


class DeviceListingTests(unittest.TestCase):
    def test_iio_devices_reports_read_only_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, mount="1, 0, 0; 0, 1, 0; 0, 0, 1")
            devices = {entry["name"]: entry for entry in iio.iio_devices(tmp)}
        accel = devices["accel_3d"]
        self.assertEqual(accel["scan_types"]["x"], "le:s16/16>>0")
        self.assertEqual(accel["scale"], "0.5")
        self.assertEqual(accel["mount_matrix"], [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
        self.assertEqual(accel["buffer_enabled"], "0")


if __name__ == "__main__":
    unittest.main()
