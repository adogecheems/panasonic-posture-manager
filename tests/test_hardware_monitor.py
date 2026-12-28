"""The last switch reading is usable only during a bounded interruption."""

import unittest
from unittest.mock import Mock

from panasonic_posture.model import HardwareStatus
from panasonic_posture.service.hardware_monitor import HardwareMonitor, HardwareObservation


class HardwareMonitorTests(unittest.TestCase):
    def test_recovery_starts_a_fresh_grace_period(self):
        query = Mock(return_value=(False, HardwareStatus.OK))
        monitor = HardwareMonitor(query, debounce_seconds=0.5, logger=Mock())
        monitor.poll(0)
        query.return_value = None, HardwareStatus.PERMISSION
        self.assertEqual(monitor.poll(0.1), HardwareObservation(None, False, HardwareStatus.PERMISSION))

        query.return_value = True, HardwareStatus.OK
        self.assertIs(monitor.poll(0.4).effective, True)
        query.side_effect = OSError("switch vanished")
        self.assertEqual(monitor.poll(0.5), HardwareObservation(None, True, HardwareStatus.READ_ERROR))
        self.assertIs(monitor.poll(0.99).effective, True)
        self.assertIsNone(monitor.poll(1.0).effective)

    def test_reset_forgets_the_pre_suspend_reading_even_if_the_next_read_is_invalid(self):
        for raw in (None, "yes", 1):
            with self.subTest(raw=raw):
                query = Mock(side_effect=[(True, HardwareStatus.OK), (raw, HardwareStatus.READ_ERROR)])
                monitor = HardwareMonitor(query, logger=Mock())
                monitor.poll(0)
                monitor.reset()
                observation = monitor.poll(0.1)
                self.assertIsNone(observation.raw)
                self.assertIsNone(observation.effective)
