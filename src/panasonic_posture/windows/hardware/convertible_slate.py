"""Narrow access to the unique ACPI laptop/slate GPIO indicator.

The Windows PDO consumes a one-byte write which toggles the indicator; it is
not an assignment API. Only the read-only service path can discover additional
standard GPIO indicators. The legacy writer opens only its original device, reads
the current raw state before every change, performs at most one toggle, and
verifies the result by reading it back. It never writes the shell tablet mode
and never patches the CSM registry cache.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes
import sys
import time
from typing import Callable, Protocol

from panasonic_posture.model import HardwareStatus
from panasonic_posture.windows.hardware.slate_journal import SlateJournal, SlateLease

SLATE_HARDWARE_ID = r"ACPI\INT33D3"

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_DEVPROP_TYPE_STRING = 0x00000012
_DEVPROP_TYPE_STRING_LIST = 0x00002012
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_NOT_FOUND = 1168
_ALLOC_LOG_CONF = 2
_RES_TYPE_IRQ = 4
_CR_NO_MORE_RES_DES = 15
_DIGCF_PRESENT = 0x00000002
_DIGCF_ALLCLASSES = 0x00000004
_INVALID_HANDLE_VALUE = C.c_void_p(-1).value
_ERROR_NO_MORE_ITEMS = 259
# The verified convertible-slate driver exposes 1 for laptop. SlateNotifier
# may write 0 to publish a software tent/stand posture to Windows.
_SLATE_RAW = 0
_LAPTOP_RAW = 1


class SlateError(OSError):
    """The supported convertible-slate indicator is unavailable or invalid."""


class SlateDeviceAbsent(SlateError):
    """Enumeration completed successfully with no supported device present."""


def slate_instance_matches(
    instance_id: object,
    hardware_id: str = SLATE_HARDWARE_ID,
) -> bool:
    """Match the ACPI hardware ID while allowing firmware instance suffixes."""
    if not isinstance(instance_id, str) or not isinstance(hardware_id, str):
        return False
    value = instance_id.strip().casefold()
    expected = hardware_id.strip().casefold()
    return bool(expected) and (value == expected or value.startswith(expected + '\\'))


class GUID(C.Structure):
    _fields_ = [
        ("data1", wintypes.DWORD),
        ("data2", wintypes.WORD),
        ("data3", wintypes.WORD),
        ("data4", C.c_ubyte * 8),
    ]


class DevInfoData(C.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("class_guid", GUID),
        ("dev_inst", wintypes.DWORD),
        ("reserved", C.c_size_t),
    ]


class DevicePropertyKey(C.Structure):
    _fields_ = [("format_id", GUID), ("property_id", wintypes.DWORD)]


_DEVICE_PROPERTIES = GUID(
    0xA45C254E, 0xDF1C, 0x4EFD, (0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0),
)
_DEVPKEY_DEVICE_HARDWARE_IDS = DevicePropertyKey(_DEVICE_PROPERTIES, 3)
_DEVPKEY_DEVICE_COMPATIBLE_IDS = DevicePropertyKey(_DEVICE_PROPERTIES, 4)
_DEVPKEY_DEVICE_PDO_NAME = DevicePropertyKey(_DEVICE_PROPERTIES, 16)
_LAPTOP_SLATE_INTERFACE = GUID(
    0x317FC439, 0x3F77, 0x41C8, (0xB0, 0x9E, 0x08, 0xAD, 0x63, 0x27, 0x2A, 0xA3),
)
_LAPTOP_SLATE_IDS = frozenset((r"acpi\pnp0c60", r"acpi\ven_pnp&dev_0c60", "*pnp0c60"))


class NativeSlateDevice:
    """Open and toggle the unique supported child device."""

    def __init__(
        self,
        *,
        expected_hardware_id: str = SLATE_HARDWARE_ID,
        read_only: bool = False,
        sleep=time.sleep,
    ) -> None:
        if sys.platform != "win32":
            raise OSError("convertible-slate access requires Windows")
        if not isinstance(expected_hardware_id, str) or not expected_hardware_id.strip():
            raise ValueError("a convertible-slate hardware ID is required")
        self.expected_hardware_id = expected_hardware_id.strip()
        self.read_only = read_only
        self.sleep = sleep
        self.handle = None
        self._bind()
        try:
            pdo_name = self._physical_device_object_name(self.expected_hardware_id)
            self.handle = self._open_pdo(pdo_name)
        except BaseException:
            self.close()
            raise

    def _bind(self) -> None:
        self.setup = C.WinDLL("setupapi", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)

        def bind(dll, name, result, *args):
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
            return function

        self.SetupDiGetClassDevsW = bind(
            self.setup,
            "SetupDiGetClassDevsW",
            wintypes.HANDLE,
            C.c_void_p,
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        )
        self.SetupDiEnumDeviceInfo = bind(
            self.setup,
            "SetupDiEnumDeviceInfo",
            wintypes.BOOL,
            wintypes.HANDLE,
            wintypes.DWORD,
            C.POINTER(DevInfoData),
        )
        self.SetupDiGetDeviceInstanceIdW = bind(
            self.setup,
            "SetupDiGetDeviceInstanceIdW",
            wintypes.BOOL,
            wintypes.HANDLE,
            C.POINTER(DevInfoData),
            wintypes.LPWSTR,
            wintypes.DWORD,
            C.POINTER(wintypes.DWORD),
        )
        self.SetupDiGetDevicePropertyW = bind(
            self.setup,
            "SetupDiGetDevicePropertyW",
            wintypes.BOOL,
            wintypes.HANDLE,
            C.POINTER(DevInfoData),
            C.POINTER(DevicePropertyKey),
            C.POINTER(wintypes.DWORD),
            C.c_void_p,
            wintypes.DWORD,
            C.POINTER(wintypes.DWORD),
            wintypes.DWORD,
        )
        self.SetupDiDestroyDeviceInfoList = bind(
            self.setup, "SetupDiDestroyDeviceInfoList", wintypes.BOOL, wintypes.HANDLE
        )
        cfg = C.WinDLL("cfgmgr32")
        self.CM_Get_Device_Interface_ListW = bind(
            cfg, "CM_Get_Device_Interface_ListW", wintypes.ULONG,
            C.POINTER(GUID), wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG,
        )
        self.CM_Get_First_Log_Conf = bind(
            cfg, "CM_Get_First_Log_Conf", wintypes.ULONG,
            C.POINTER(C.c_size_t), wintypes.DWORD, wintypes.ULONG,
        )
        self.CM_Get_Next_Res_Des = bind(
            cfg, "CM_Get_Next_Res_Des", wintypes.ULONG,
            C.POINTER(C.c_size_t), C.c_size_t, wintypes.ULONG, C.POINTER(wintypes.ULONG), wintypes.ULONG,
        )
        self.CM_Free_Log_Conf_Handle = bind(cfg, "CM_Free_Log_Conf_Handle", wintypes.ULONG, C.c_size_t)
        self.CM_Free_Res_Des_Handle = bind(cfg, "CM_Free_Res_Des_Handle", wintypes.ULONG, C.c_size_t)
        self.CreateFileW = bind(
            self.kernel,
            "CreateFileW",
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        self.ReadFile = bind(
            self.kernel,
            "ReadFile",
            wintypes.BOOL,
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            C.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        )
        self.WriteFile = bind(
            self.kernel,
            "WriteFile",
            wintypes.BOOL,
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            C.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        )
        self.CloseHandle = bind(
            self.kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE
        )

    def _device_ids(self, handle, info: DevInfoData, key: DevicePropertyKey) -> set[str]:
        """Read an exact DEVPROP_TYPE_STRING_LIST. Missing optional IDs are normal."""
        kind, size = wintypes.DWORD(), wintypes.DWORD()
        buffer = C.create_string_buffer(1024)
        while not self.SetupDiGetDevicePropertyW(
            handle, C.byref(info), C.byref(key), C.byref(kind), buffer,
            len(buffer), C.byref(size), 0,
        ):
            error = C.get_last_error()
            if error == _ERROR_NOT_FOUND:
                return set()
            if error != _ERROR_INSUFFICIENT_BUFFER or not len(buffer) < size.value <= 65536:
                raise SlateError(error, "cannot read ACPI device identities")
            buffer = C.create_string_buffer(size.value)
        if (kind.value != _DEVPROP_TYPE_STRING_LIST or size.value > len(buffer)
                or size.value % 2 or size.value < 2):
            raise SlateError("invalid ACPI device identity list")
        try:
            text = buffer[:size.value].decode("utf-16-le")
        except UnicodeDecodeError as error:
            raise SlateError("invalid ACPI device identity encoding") from error
        if text in ("\0", "\0\0"):
            return set()
        if text.startswith("\0") or not text.endswith("\0\0") or "\0\0" in text[:-1]:
            raise SlateError("invalid ACPI device identity terminator")
        return set(text[:-2].casefold().split("\0"))

    def _has_interrupt(self, info: DevInfoData) -> bool:
        # PNP0C60 also covers software-injected indicators. Only extend the
        # physical reader to devices with their own allocated interrupt.
        config, resource = C.c_size_t(), C.c_size_t()
        if self.CM_Get_First_Log_Conf(C.byref(config), info.dev_inst, _ALLOC_LOG_CONF):
            raise SlateError("cannot inspect ACPI indicator resources")
        try:
            status = self.CM_Get_Next_Res_Des(C.byref(resource), config, _RES_TYPE_IRQ, None, 0)
            if status == _CR_NO_MORE_RES_DES:
                return False
            if status:
                raise SlateError("cannot verify ACPI indicator interrupt")
            self.CM_Free_Res_Des_Handle(resource)
            return True
        finally:
            self.CM_Free_Log_Conf_Handle(config)

    def _matches_indicator(self, handle, info: DevInfoData, instance: str, hardware_id: str) -> bool:
        if slate_instance_matches(instance, hardware_id):
            return True
        if (not self.read_only or hardware_id != SLATE_HARDWARE_ID
                or not instance.casefold().startswith("acpi\\")):
            return False
        ids = self._device_ids(handle, info, _DEVPKEY_DEVICE_HARDWARE_IDS)
        if hardware_id.casefold() in ids:
            return True
        # The standard ACPI laptop/slate indicator can have a vendor-specific
        # hardware ID. Its compatible ID alone does not prove a driver is active.
        ids.update(self._device_ids(handle, info, _DEVPKEY_DEVICE_COMPATIBLE_IDS))
        if ids.isdisjoint(_LAPTOP_SLATE_IDS) or not self._has_interrupt(info):
            return False
        interfaces = C.create_unicode_buffer(4096)
        result = self.CM_Get_Device_Interface_ListW(
            C.byref(_LAPTOP_SLATE_INTERFACE), instance, interfaces, len(interfaces), 0,
        )
        if result or not interfaces.value:
            raise SlateError("ACPI laptop/slate interface is unavailable")
        return True

    def _physical_device_object_name(self, hardware_id: str) -> str:
        handle = self.SetupDiGetClassDevsW(
            None, None, None, _DIGCF_PRESENT | _DIGCF_ALLCLASSES
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            raise SlateError(C.get_last_error(), "cannot enumerate Windows devices")
        try:
            found = []
            index = 0
            while True:
                info = DevInfoData()
                info.size = C.sizeof(info)
                if not self.SetupDiEnumDeviceInfo(handle, index, C.byref(info)):
                    error = C.get_last_error()
                    if error == _ERROR_NO_MORE_ITEMS:
                        break
                    raise SlateError(error, "cannot enumerate Windows devices")
                buffer = C.create_unicode_buffer(512)
                if not self.SetupDiGetDeviceInstanceIdW(
                    handle, C.byref(info), buffer, len(buffer), None
                ):
                    raise SlateError(C.get_last_error(), "cannot read device identity")
                if self._matches_indicator(handle, info, buffer.value, hardware_id):
                    found.append(info)
                index += 1
            if not found:
                raise SlateDeviceAbsent("convertible-slate device is absent")
            if len(found) != 1:
                raise SlateError("convertible-slate device is ambiguous")
            size = wintypes.DWORD()
            buffer = C.create_unicode_buffer(512)
            kind = wintypes.DWORD()
            function = self.SetupDiGetDevicePropertyW
            if not function(
                handle,
                C.byref(found[0]),
                C.byref(_DEVPKEY_DEVICE_PDO_NAME),
                C.byref(kind),
                C.cast(buffer, C.c_void_p),
                C.sizeof(buffer),
                C.byref(size),
                0,
            ):
                raise SlateError(
                    C.get_last_error(), "cannot read the convertible-slate device path"
                )
            pdo = buffer.value
            if (
                kind.value != _DEVPROP_TYPE_STRING
                or not 2 <= size.value <= C.sizeof(buffer)
                or not pdo.startswith("\\Device\\")
                or len(pdo) > 256
                or any(char in pdo for char in "\0\r\n")
            ):
                raise SlateError("the convertible-slate device path is invalid")
            return pdo
        finally:
            self.SetupDiDestroyDeviceInfoList(handle)

    def _open_pdo(self, pdo_name: str):
        path = r"\\.\GLOBALROOT" + pdo_name
        handle = self.CreateFileW(
            path,
            _GENERIC_READ if self.read_only else _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            error = C.get_last_error()
            raise SlateError(
                error,
                "cannot open the convertible-slate indicator; configure "
                "LaptopSlateExclusiveAccess=0 and restart Windows",
            )
        return handle

    def close(self) -> None:
        if getattr(self, "handle", None) not in (None, _INVALID_HANDLE_VALUE):
            handle = self.handle
            self.handle = None
            if not self.CloseHandle(handle):
                raise OSError(C.get_last_error(), "cannot close convertible-slate device")

    def _raw_read(self) -> int:
        if self.handle is None:
            raise SlateError("convertible-slate device is closed")
        data, count = C.create_string_buffer(1), wintypes.DWORD()
        if not self.ReadFile(self.handle, data, 1, C.byref(count), None):
            raise SlateError(C.get_last_error(), "convertible-slate read failed")
        if count.value != 1 or data.raw[0] not in (_LAPTOP_RAW, _SLATE_RAW):
            raise SlateError("convertible-slate returned an invalid state")
        return data.raw[0]

    def read(self) -> bool:
        """Return True for slate/tablet use and False for laptop use."""

        return self._raw_read() == _SLATE_RAW

    def set(self, slate: bool) -> bool:
        """Idempotently set slate state and verify at most one toggle."""

        if type(slate) is not bool:
            raise ValueError("slate state must be boolean")
        expected = _SLATE_RAW if slate else _LAPTOP_RAW
        before = self._raw_read()
        if before == expected:
            return False
        data, count = C.create_string_buffer(b"\x01", 1), wintypes.DWORD()
        if not self.WriteFile(self.handle, data, 1, C.byref(count), None):
            raise SlateError(C.get_last_error(), "convertible-slate write failed")
        if count.value != 1:
            raise SlateError("convertible-slate write was not accepted")
        for _ in range(10):
            if self._raw_read() == expected:
                return True
            self.sleep(0.05)
        raise SlateError("convertible-slate read-back did not match the request")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


class SlateDevice(Protocol):
    def read(self) -> bool: ...
    def set(self, slate: bool) -> bool: ...
    def close(self) -> None: ...


class SlateNotifier:
    """Publish app posture through the CSM, gated by the physical ETW source."""

    def __init__(
        self,
        device: SlateDevice,
        journal: SlateJournal | None = None,
        *,
        hardware_query: Callable[[], tuple[bool | None, HardwareStatus]],
    ) -> None:
        self.device = device
        self.journal = journal
        self.hardware_query = hardware_query
        self.original: bool | None = None
        self.last: bool | None = None
        self.pending: SlateLease | None = None
        self.closed = False
        try:
            self.pending = journal.load(quarantine=False) if journal is not None else None
        except BaseException:
            device.close()
            raise
        try:
            current = bool(device.read())
            self.original = self.pending.original if self.pending is not None else current
            self.last = current
        except (OSError, ValueError):
            # Keep the backend's primary failure at the first posture request.
            if self.pending is not None:
                self.original = self.pending.original

    @staticmethod
    def desired(mode: str) -> bool | None:
        if mode in ("tent", "stand", "tablet", "hardware"):
            return True
        if mode == "laptop":
            return False
        return None

    def _require_hardware(self) -> bool:
        try:
            hardware, status = self.hardware_query()
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise SlateError('physical tablet state is unavailable') from error
        if type(hardware) is not bool or status != HardwareStatus.OK:
            raise SlateError('physical tablet state is unavailable')
        return hardware

    def _recover(self) -> bool:
        """Restore the journal's startup value before applying a new posture."""
        if self.pending is None:
            return False
        original = self.pending.original
        changed = bool(self.device.set(original))
        if self.journal is not None:
            self.journal.clear()
        self.pending = None
        self.original = original
        self.last = original
        return changed

    def sync_mode(self, mode: str) -> bool:
        if self.closed:
            raise SlateError("convertible-slate notifier is closed")
        desired = self.desired(mode)
        if desired is None:
            return False
        hardware = self._require_hardware()
        if hardware and desired is False:
            # A software task can finish after Event 115 has already made the
            # physical tablet authoritative. Never publish that stale laptop
            # result over the active tablet lease.
            return False
        if self.pending is None and self.journal is not None:
            # Isolation mutates the recovery record and must use the same
            # healthy physical gate as device writes. Construction is read-only.
            self.pending = self.journal.load()
            if self.pending is not None:
                self.original = self.pending.original
        if self.pending is not None and self.pending.desired == desired:
            # A pending lease that already targets this posture is still the
            # same software ownership. Replaying its original laptop value
            # would briefly drop the tablet signal when tent/stand hands over
            # to the physical tablet (or when a session restarts in tent).
            self.original = self.pending.original
            changed = bool(self.device.set(desired))
            self.last = desired
            if desired == self.original:
                if self.journal is not None:
                    self.journal.clear()
                self.pending = None
            return changed
        self._recover()
        if self.original is None:
            self.original = bool(self.device.read())
        temporary = desired != self.original
        if temporary and self.journal is not None:
            self.journal.save(self.original, desired)
            self.pending = SlateLease(self.original, desired)
        changed = bool(self.device.set(desired))
        if not temporary and self.journal is not None:
            self.journal.clear()
            self.pending = None
        self.last = desired
        return changed

    def release(self) -> None:
        """Return the indicator to its startup value, keeping the lease reusable."""

        if self.closed:
            return
        if self.original is None and self.pending is None:
            return
        if (self.pending is None and self.original is not None
                and self.last == self.original
                and (self.journal is None or self.journal.load(quarantine=False) is None)):
            return
        self._require_hardware()
        if self.pending is not None:
            self._recover()
            return
        self.device.set(self.original)
        if self.journal is not None:
            self.journal.clear()
        self.last = self.original

    def close(self) -> None:
        if self.closed:
            return
        try:
            self.release()
        finally:
            self.closed = True
            self.device.close()


__all__ = [
    "NativeSlateDevice", "SLATE_HARDWARE_ID", "SlateError", "SlateDeviceAbsent", "SlateNotifier",
    "slate_instance_matches",
]
