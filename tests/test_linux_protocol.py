"""Versioned D-Bus signatures and stable error messages."""

import unittest
import xml.etree.ElementTree as ET

from panasonic_posture.linux.contracts import protocol
from panasonic_posture.policy import PolicyConfig


class ErrorCodeTests(unittest.TestCase):
    def test_round_trip_with_detail(self):
        message = protocol.error_message(protocol.ErrorCode.DISPLAY_LAYOUT, "external screen")
        self.assertEqual(message, "display-layout-conflict: external screen")
        self.assertEqual(
            protocol.split_error(message),
            (protocol.ErrorCode.DISPLAY_LAYOUT, "external screen"),
        )

    def test_round_trip_without_detail(self):
        self.assertEqual(
            protocol.split_error(protocol.error_message(protocol.ErrorCode.INVALID_MODE)),
            (protocol.ErrorCode.INVALID_MODE, None),
        )

    def test_unknown_message_becomes_internal(self):
        code, detail = protocol.split_error("some old backend text")
        self.assertEqual(code, protocol.ErrorCode.INTERNAL)
        self.assertEqual(detail, "some old backend text")


class ContractTests(unittest.TestCase):
    def test_iio_failover_leaves_time_for_the_first_sysfs_sample(self):
        self.assertGreaterEqual(PolicyConfig().stale_seconds - protocol.IIO_NO_SAMPLE_SECONDS, 2.0)

    def test_identity_constants(self):
        self.assertEqual(protocol.NAME, "work.mmoe.panasonic.Posture")
        self.assertEqual(protocol.PATH, "/work/mmoe/panasonic/Posture")
        self.assertEqual(protocol.SESSION_NAME_PREFIX, protocol.NAME + ".Session.")
        self.assertEqual(protocol.session_name(1000),
                         "work.mmoe.panasonic.Posture.Session.u1000")
        self.assertTrue(protocol.session_name(1000).startswith(
            protocol.SESSION_NAME_PREFIX))
        self.assertEqual(protocol.POLKIT_ACTION, protocol.NAME + ".configure")
        self.assertEqual(protocol.STATE_VERSION, 2)
        self.assertEqual(protocol.RELAY_PROTOCOL, 4)

    def test_dbus_signatures(self):
        interface = ET.fromstring(protocol.DBUS_XML).find("interface")
        self.assertEqual(interface.get("name"), protocol.IFACE)
        methods = {
            method.get("name"): tuple(
                "".join(arg.get("type") for arg in method.findall("arg")
                        if arg.get("direction") == direction)
                for direction in ("in", "out")
            ) for method in interface.findall("method")
        }
        self.assertEqual(methods, {
            "GetState": ("", "s"), "SetMode": ("s", ""), "Retry": ("", ""),
            "SetTentEnabled": ("b", ""), "SetTentPrompt": ("b", ""),
            "SetStandPrompt": ("b", ""), "CalibrateSensor": ("", ""),
            "ResetSensorCalibration": ("", ""), "ConfirmTent": ("u", ""),
            "ConfirmStand": ("u", ""), "SessionWake": ("ut", ""),
            "SessionUpdate": ("ubss", ""), "SessionUpdateUnattended": ("ubss", ""),
        })
