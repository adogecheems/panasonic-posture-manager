"""Linux composition root for the privileged system service.

The D-Bus daemon should only own a connection, dispatch methods and manage
GLib sources.  This module is the one place that knows how the domain,
hardware monitoring, sensor acquisition and privileged actuator fit together.
Keeping construction here makes the wiring testable without importing GI and
prevents the daemon shell from growing another set of dependencies.
"""

from __future__ import annotations

import logging
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ...controller import Controller
from ...model import DeviceInfo, HardwareStatus, StateSnapshot
from ...presentation import PosePresentation
from ...service.engine import Engine
from ...service.ports import HardwareOutput
from .access import AccessControl
from .actuator import Actuator, SwitchScanError
from ..hardware.boot_switch import EventSource, event_device, take_boot_sample
from ..hardware.profile import load_profile
from ..hardware.sysfs import SwitchReader
from .sensor import SensorManager, linux_sample_clock
from .settings import DEFAULT_SETTINGS_PATH, SettingsStore

LOG = logging.getLogger(__name__)


@dataclass
class _BootSwitch:
    """Use the startup sample only until intel-hid registers its switch."""

    _reader: SwitchReader
    _sample: bool | None
    _source: EventSource

    def output(self, actuator: Actuator) -> HardwareOutput | None:
        if self._sample is not True:
            return None

        def keep(now: float) -> bool:
            try:
                confirmed = actuator.keep_switch(now)
            except SwitchScanError:
                self.invalidate()
                raise
            if confirmed is None:
                # The relay saw a switch between polls. Never replay this
                # sample even if the new node is already gone at the next poll.
                self.invalidate()
                return False
            return confirmed

        return HardwareOutput(lambda: self._sample is True, keep)

    def read(self) -> tuple[bool | None, HardwareStatus]:
        # Discard first so even a failed read or a lost event source prevents
        # replaying the startup sample after a device change.
        sample, self._sample = self._sample, None
        value, status = self._reader.read()
        if (sample is not None and value is False and status is HardwareStatus.ABSENT
                and event_device() == self._source):
            self._sample = sample
            return sample, HardwareStatus.OK
        return value, status

    def invalidate(self) -> None:
        self._sample = None
        self._reader.invalidate()


@dataclass
class ServiceApplication:
    """Instantiated service collaborators and their lifecycle boundary."""

    profile: Any
    controller: Controller
    presentation: PosePresentation
    settings: SettingsStore
    access: AccessControl
    sensor: Any
    switch: Any
    actuator: Any
    engine: Engine

    @classmethod
    def create(
        cls,
        *,
        stop: threading.Event,
        config_path: str | Path = DEFAULT_SETTINGS_PATH,
        development: bool = False,
        instance: str | None = None,
        on_state: Callable[[StateSnapshot], None] | None = None,
        profile: Any | None = None,
        controller: Controller | None = None,
        presentation: PosePresentation | None = None,
        settings: Any | None = None,
        access: Any | None = None,
        sensor: Any | None = None,
        switch: Any | None = None,
        actuator: Any | None = None,
    ) -> "ServiceApplication":
        """Build a complete application, allowing each edge to be replaced.

        Production uses the defaults.  Tests may inject fakes without touching
        real hardware, D-Bus, root-only device nodes or the user's settings.
        """
        resolved_profile = profile if profile is not None else load_profile()
        resolved_controller = controller if controller is not None else Controller(
            config=getattr(resolved_profile, "policy", None)
        )
        if resolved_controller.generation == 0:
            # A random starting generation makes feedback from a previous
            # service instance useless instead of accidentally matching.
            resolved_controller.generation = secrets.randbits(31)
        resolved_presentation = (
            presentation if presentation is not None else PosePresentation(resolved_controller.config)
        )
        resolved_settings = settings if settings is not None else SettingsStore(config_path)
        resolved_access = access if access is not None else AccessControl(None)
        resolved_sensor = sensor if sensor is not None else SensorManager(
            stop, resolved_profile, managed=True, clock=linux_sample_clock
        )
        resolved_switch = switch
        if resolved_switch is None:
            name = getattr(resolved_profile, "switch_name", None)
            resolved_switch = SwitchReader(name)
            if not development:
                source = event_device()
                sample = take_boot_sample(source)
                if sample is not None and source is not None:
                    resolved_switch = _BootSwitch(resolved_switch, sample, source)
        resolved_actuator = (
            actuator if actuator is not None else Actuator(resolved_profile)
        )
        hardware_output = None
        if isinstance(resolved_switch, _BootSwitch):
            hardware_output = resolved_switch.output(resolved_actuator)
        engine = Engine(
            controller=resolved_controller,
            sensor=resolved_sensor,
            actuator=resolved_actuator,
            hardware_output=hardware_output,
            touch_observer=Actuator(touch_only=True) if actuator is None else None,
            presentation=resolved_presentation,
            settings=resolved_settings,
            device=DeviceInfo(
                id=str(getattr(resolved_profile, "id", "generic") or "generic"),
                product=str(getattr(resolved_profile, "product", "") or ""),
                vendor=str(getattr(resolved_profile, "vendor", "") or ""),
                support_tier=str(
                    getattr(resolved_profile, "support_tier", "compatible") or "compatible"
                ),
                platform="linux",
            ),
            hardware_query=resolved_switch.read,
            instance=instance,
            development=development,
            clock=linux_sample_clock,
            on_state=on_state,
        )
        return cls(
            profile=resolved_profile,
            controller=resolved_controller,
            presentation=resolved_presentation,
            settings=resolved_settings,
            access=resolved_access,
            sensor=resolved_sensor,
            switch=resolved_switch,
            actuator=resolved_actuator,
            engine=engine,
        )

    def start(self) -> None:
        self.engine.start()

    def sleep_event(self, suspended: bool) -> None:
        """Invalidate cached devices across suspend before resetting the engine."""
        invalidate = getattr(self.switch, "invalidate", None)
        if invalidate is not None:
            try:
                invalidate()
            except Exception:  # noqa: BLE001 - sleep handling must proceed
                LOG.exception("cannot invalidate the hardware switch cache")
        self.engine.sleep_event(suspended)

    def close(self) -> None:
        """Stop the transaction pipeline and the background sensor thread."""
        try:
            self.engine.shutdown()
        except Exception:  # noqa: BLE001 - continue closing other resources
            LOG.exception("engine shutdown failed")
        try:
            self.sensor.close()
        except Exception:  # noqa: BLE001 - shutdown must always complete
            LOG.exception("sensor shutdown failed")


__all__ = ["ServiceApplication"]
