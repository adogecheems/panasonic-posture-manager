"""Windows screen-only execution cannot acquire input ownership."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from panasonic_posture.model import HardwareStatus, SensorInfo, SensorReading
from panasonic_posture.service.ports import ActuatorError
from panasonic_posture.windows.hardware.display_only_input import DisplayOnlyInput
from panasonic_posture.windows.hardware.machine_profile import resolve_windows_profile
from panasonic_posture.windows.service.application import create_hardware_runtime


class OptionalInputTests(unittest.TestCase):
    def test_installed_engine_keeps_internal_input_available_in_each_manual_mode(self):
        now = 10.
        sensor = SimpleNamespace(
            info=SensorInfo(ready=True, backend='windows-winrt'),
            reading=lambda: SensorReading((0., 0., -9.81), now),
        )
        profile = resolve_windows_profile(('Panasonic Corporation', 'CFQV8'))
        with patch('panasonic_posture.windows.service.application.WindowsSensor', return_value=sensor), \
             patch('panasonic_posture.windows.service.application.IndicatorSwitch') as switch:
            switch.return_value.query.return_value = False, HardwareStatus.OK
            engine = create_hardware_runtime(runtime=Mock(), settings=object(), profile=profile,
                                             wake=Mock(), clock=lambda: now).engine
        self.addCleanup(engine.shutdown)
        for mode in ('laptop', 'tent', 'stand'):
            with self.subTest(mode=mode):
                engine.set_mode(mode)
                now += .1
                engine.tick()
                self.assertEqual(engine.state.target.mode, mode)
                self.assertFalse(engine.state.target.disable_internal_input)
                self.assertIsNone(engine.state.applied)

    def test_input_operations_are_explicitly_unavailable(self):
        adapter = DisplayOnlyInput()
        for method in (adapter.keep, adapter.follow_hardware, adapter.request_wake):
            with self.subTest(operation=method.__name__), self.assertRaises(ActuatorError):
                method(1)
        self.assertFalse(adapter.running)
