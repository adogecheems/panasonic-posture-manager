"""Windows JSON transport and per-settings process lifetime checks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from panasonic_posture.model import StateSnapshot, Target
from panasonic_posture.windows.common.instance import InstanceLock
from panasonic_posture.windows.ipc.frames import (
    MAX_FRAME,
    ProtocolError,
    decode,
    encode,
)
from panasonic_posture.windows.ipc.rpc import validated_hardware_state


class FrameTests(unittest.TestCase):
    def test_bounded_strict_frames(self):
        value = {
            'version': 1,
            'type': 'request',
            'id': 1,
            'method': 'get_state',
            'params': {},
        }
        self.assertEqual(decode(encode(value)), value)
        for frame in (
            b'{}',
            b'[]\n',
            b'{"version":true}\n',
            b'x' * (MAX_FRAME + 1),
            b'{"version":1,"version":1}\n',
            b'{"version":1,"x":NaN}\n',
        ):
            with self.subTest(frame=frame[:40]), self.assertRaises(ProtocolError):
                decode(frame)

    def test_non_utf8_and_missing_delimiter_are_rejected(self):
        for frame in (b'{"version":1}\xff\n', b'{"version":1}'):
            with self.subTest(frame=frame), self.assertRaises(ProtocolError):
                decode(frame)


class SnapshotTests(unittest.TestCase):
    def test_decoded_snapshots_need_no_second_json_pass(self):
        for applied in (None, Target(mode='tent', rotation=180)):
            with self.subTest(applied=applied):
                snapshot = StateSnapshot(instance='one', sensor_source='windows-winrt', applied=applied)
                data = decode(encode(dict(version=1, state=snapshot.to_dict())))['state']
                with patch('json.dumps', side_effect=AssertionError('redundant JSON encoding')):
                    parsed = validated_hardware_state(data)
                data['target']['mode'] = 'stand'
                self.assertEqual(parsed, snapshot)

    def test_extensions_remain_json_and_required_fields_stay_strict(self):
        snapshot = StateSnapshot(instance='one', sensor_source='windows-winrt', applied=Target())
        for part in ('state', 'target', 'applied'):
            with self.subTest(part=part):
                data = snapshot.to_dict()
                section = data if part == 'state' else data[part]
                section['extra'] = [1, 'future']
                self.assertEqual(validated_hardware_state(data), snapshot)
                section['extra'] = [float('inf')]
                with self.assertRaises(ProtocolError):
                    validated_hardware_state(data)
        for field, bad in (('version', 2.0), ('generation', True), ('target', {'rotation': False})):
            with self.subTest(field=field), self.assertRaises(ProtocolError):
                validated_hardware_state({**snapshot.to_dict(), field: bad})
        data = snapshot.to_dict()
        del data['hardware']
        with self.assertRaises(ProtocolError):
            validated_hardware_state(data)


class InstanceLockTests(unittest.TestCase):
    def test_settings_lock_rejects_competing_host_and_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            with InstanceLock(path):
                with self.assertRaises(OSError):
                    with InstanceLock(path):
                        self.fail('competing instance acquired the same settings')
            with InstanceLock(path):
                pass


if __name__ == '__main__':
    unittest.main()
