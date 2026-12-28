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


class ParseTypeTests(unittest.TestCase):
    def test_sample_formats(self):
        for text, order, signed, bits, storage, shift in (
            ("le:s32/32>>0", "little", True, 32, 32, 0),
            ("be:u32/32>>0", "big", False, 32, 32, 0),
            ("le:s24/32>>8", "little", True, 24, 32, 8),
            ("s16/16>>0", "little", True, 16, 16, 0),
            ("le:s16/16>>0", "little", True, 16, 16, 0),
            ("le:u8/8>>0", "little", False, 8, 8, 0),
            ("le:s64/64>>0", "little", True, 64, 64, 0),
        ):
            with self.subTest(text=text):
                kind = iio.parse_type(text)
                self.assertEqual(kind, iio.SampleType(order, signed, bits, storage, shift))
                self.assertEqual(kind.size, storage // 8)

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


class DecodeTests(unittest.TestCase):
    def test_decode_samples_in_storage_order(self):
        for text, layout, values in (
            ("le:s32/32>>0", "<iii", (-1, 0, 123456)),
            ("le:s16/16>>0", "<hhh", (-1, 0, 1234)),
            ("be:u32/32>>0", ">III", (1, 2, 3)),
            ("le:s64/64>>0", "<q", (-2**40,)),
            ("le:u8/8>>0", "B", (255,)),
        ):
            with self.subTest(text=text):
                types = (iio.parse_type(text),) * len(values)
                self.assertEqual(iio.decode_sample(struct.pack(layout, *values), types), values)

    def test_masked_bits_ignore_padding(self):
        kind = iio.parse_type("le:u12/16>>0")
        self.assertEqual(kind.decode(struct.pack("<H", 0xF123)), 0x123)

    def test_shift_moves_value_into_place(self):
        kind = iio.parse_type("le:s24/32>>8")
        raw = struct.pack("<I", 0xFFABCDEF)
        # (0xFFABCDEF >> 8) & 0xFFFFFF = 0xFFABCD, sign bit (23) set -> negative.
        self.assertEqual(kind.decode(raw), 0xFFABCD - 0x1000000)

    def test_sign_extension_of_narrow_field(self):
        kind = iio.parse_type("le:s12/16>>0")
        self.assertEqual(kind.decode(struct.pack("<H", 0x0FFF)), -1)
        self.assertEqual(kind.decode(struct.pack("<H", 0x07FF)), 0x7FF)

    def test_rejects_short_or_long_samples(self):
        kind = iio.parse_type("le:s32/32>>0")
        with self.assertRaises(ValueError):
            iio.decode_sample(b"\0" * 8, (kind, kind, kind))
        with self.assertRaises(ValueError):
            iio.decode_sample(b"\0" * 16, (kind, kind, kind))


class ChannelLayoutTests(unittest.TestCase):
    def test_channel_indices_define_buffer_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(
                tmp,
                indices={"x": 2, "y": 0, "z": 1},
                types={"x": "le:s16/16>>0", "y": "le:u8/8>>0",
                       "z": "le:s32/32>>0"},
            )
            axes, types = iio.scan_plan(device)
        self.assertEqual(axes, ("y", "z", "x"))
        self.assertEqual([kind.size for kind in types], [1, 4, 2])

    def test_missing_indices_fall_back_to_declared_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp)
            axes, types = iio.scan_plan(device)
        self.assertEqual(axes, ("x", "y", "z"))
        self.assertEqual(len(types), 3)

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


class MountMatrixTests(unittest.TestCase):
    def test_mount_matrix_separators(self):
        for text, expected in (
            ("1, 0, 0; 0, 1, 0; 0, 0, 1", (1, 0, 0, 0, 1, 0, 0, 0, 1)),
            ("0,-1,0,1,0,0,0,0,1", (0, -1, 0, 1, 0, 0, 0, 0, 1)),
        ):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                write(Path(tmp) / "in_accel_mount_matrix", text)
                self.assertEqual(iio.read_iio_mount(tmp), expected)

    def test_missing_or_invalid_matrix_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(iio.read_iio_mount(tmp))
            write(Path(tmp) / "in_accel_mount_matrix", "1 2 3")
            self.assertIsNone(iio.read_iio_mount(tmp))
            write(Path(tmp) / "in_accel_mount_matrix", "1 2 3 4 5 6 7 8 nan")
            self.assertIsNone(iio.read_iio_mount(tmp))
            write(Path(tmp) / "in_accel_mount_matrix", "1 2 3 4 5 6 7 8 x")
            self.assertIsNone(iio.read_iio_mount(tmp))


class AccelSessionTests(unittest.TestCase):
    def test_queued_scans_publish_only_the_latest_pose(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = make_device(tmp, indices={"x": 2, "y": 0, "z": 1}, scale="0.5")
            write(device / "scan_elements" / "in_temp_en", 0)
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
            ("axis order", {"indices": {"x": 2, "y": 0, "z": 1}},
             None, struct.pack("<hhh", 100, 200, 300), (150, 50, 100)),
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

    def test_setup_requires_a_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp)
            trigger = Path(tmp) / "trigger0" / "name"
            trigger.unlink()
            accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
            with self.assertRaises(iio.Unavailable):
                accel.setup()

    def test_setup_rejects_zero_or_non_finite_scale(self):
        for scale in ("0", "-0.0", "nan", "inf"):
            with self.subTest(scale=scale), tempfile.TemporaryDirectory() as tmp:
                make_device(tmp, scale=scale)
                accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
                with self.assertRaises(iio.Unavailable):
                    accel.setup()

    def test_setup_requires_an_idle_buffer_and_readable_restore_values(self):
        for path, value in (("buffer/enable", "1"), ("buffer/enable", "?"),
                            ("buffer/enable", None), ("trigger/current_trigger", None)):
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

    def test_missing_device_raises_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
            with self.assertRaises(iio.Unavailable):
                accel.setup()

    def test_falls_back_to_a_single_differently_named_accelerometer(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, name="kxcjk1013")
            descriptor = os.open(os.devnull, os.O_RDONLY)
            accel = iio.Accel(
                threading.Event(),
                "accel_3d",
                root=tmp,
                open_device=lambda _path: descriptor,
            )
            try:
                accel.setup()
                self.assertEqual(accel.device.name, "iio:device0")
            finally:
                accel.close()

    def test_ambiguous_generic_accelerometers_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, name="kxcjk1013")
            make_device(tmp, index=1, name="bmi160")
            accel = iio.Accel(threading.Event(), "accel_3d", root=tmp)
            with self.assertRaisesRegex(iio.Unavailable, "multiple IIO accelerometer"):
                accel.setup()

    def test_ambiguous_devices_raise_unavailable(self):
        # The sysfs fallback already requires exactly one matching device; the
        # IIO path must not silently pick the first of two identical sensors.
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp)
            duplicate = Path(tmp) / "iio:device1"
            duplicate.mkdir()
            (duplicate / "name").write_text("accel_3d\n", encoding="utf-8")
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

    def test_invalid_constructor_mount_is_rejected(self):
        with self.assertRaises(ValueError):
            iio.Accel(threading.Event(), mount=(1, 0, 0))
        with self.assertRaises(ValueError):
            iio.Accel(threading.Event(), mount=(1, 0, 0, 0, 1, 0, 0, 0, float("nan")))


class DeviceListingTests(unittest.TestCase):
    def test_iio_devices_reports_read_only_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_device(tmp, mount="1,0,0,0,1,0,0,0,1")
            make_device(tmp, index=2, name="als")
            devices = {entry["name"]: entry for entry in iio.iio_devices(tmp)}
        self.assertIn("accel_3d", devices)
        accel = devices["accel_3d"]
        self.assertEqual(accel["scan_types"]["x"], "le:s16/16>>0")
        self.assertEqual(accel["scan_indices"], {})
        self.assertEqual(accel["scale"], "0.5")
        self.assertEqual(accel["mount_matrix"], [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
        self.assertEqual(accel["buffer_enabled"], "0")


if __name__ == "__main__":
    unittest.main()
