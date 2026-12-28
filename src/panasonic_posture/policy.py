"""Classify posture from the caller's time, sensor sample and tablet switch.

The controller turns the resulting mode into a target. The service and
session adapters apply it and report the outcome separately.

Internal modes
--------------

``L`` laptop
    Normal laptop posture.
``P`` tent prompt
    Wait for confirmation before entering tent mode.
``Q`` stand prompt
    Wait for confirmation when the stand prompt is enabled.
``T`` tent
    Tent posture with the screen rotated 180 degrees.
``S`` stand
    Stand posture with the screen at its normal orientation.
``H`` hardware
    The physical tablet switch overrides software mode selection.
``D`` disabled
    Wait for a reliable switch reading and sufficient sensor evidence.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, fields
from enum import Enum, auto

from .model import SensorReading
from .mounting import vector_components

# --- Internal modes ---------------------------------------------------------

MODE_LAPTOP = "L"
MODE_TENT_PROMPT = "P"
MODE_STAND_PROMPT = "Q"
MODE_TENT = "T"
MODE_STAND = "S"
MODE_HARDWARE = "H"
MODE_DISABLED = "D"

POLICY_MODES = (
    MODE_LAPTOP,
    MODE_TENT_PROMPT,
    MODE_STAND_PROMPT,
    MODE_TENT,
    MODE_STAND,
    MODE_HARDWARE,
    MODE_DISABLED,
)

# Gravity magnitude acceptance window for healthy 1 g sensors.  Samples
# outside it (free fall, shocks, wrong scale, bad mount) are invalid and never
# update the validity anchors.
MIN_MAGNITUDE = 7.5
MAX_MAGNITUDE = 12.0


@dataclass(frozen=True)
class PolicyConfig:
    """Posture angles in degrees, timing in seconds and smoothing limits.

    ``history_max_samples`` bounds memory even when timestamps stop advancing.
    """

    enter_seconds: float = 0.6
    # Stand mode has its own, longer exit debounce.  It must outlast the
    # IIO/sysfs source hand-off so a source change cannot look like a posture
    # change and restart the whole takeover.
    stand_leave_seconds: float = 2.0
    # A confirmed tent can be on the way to physical tablet mode.  The ETW
    # switch event arrives after the hinge geometry has already passed through
    # a laptop-like intermediate angle (observed around 1.2 seconds on CFQV8).
    # Keep the confirmed display in tent until the switch can take over; a
    # genuinely settled laptop pose still releases after this bounded window.
    tent_leave_seconds: float = 2.0
    # A confirmed tent mode may be restored without another prompt when the
    # device briefly leaves and re-enters the tent zone (for example while the
    # user adjusts the hinge).  A settled laptop pose cancels this grace;
    # a stale exit never skips confirmation either.
    tent_reentry_seconds: float = 5.0
    # The IIO/sysfs hand-off on this sensor hub can take more than two
    # seconds.  Releasing a software takeover on the first short gap makes the
    # relay stop and start again, which looks like the posture itself is
    # alternating between stand and laptop.  Keep the last decision through a
    # full hand-off, but still release it when the sensor is genuinely gone.
    stale_seconds: float = 5.0
    history_seconds: float = 0.75
    stable_seconds: float = 0.45
    history_max_samples: int = 128
    tent_min_pitch: float = 65.0
    tent_max_pitch: float = 115.0
    tent_max_roll: float = 25.0
    # Hold bands include the full entry zone so noise near a threshold
    # cannot immediately undo a recognised posture.
    tent_hold_min_pitch: float = 45.0
    tent_hold_max_pitch: float = 155.0
    tent_hold_max_roll: float = 40.0
    stand_min_flat: float = 155.0
    stand_hold_min_flat: float = 130.0
    settle_max_angle_degrees: float = 8.0

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if type(value) not in (int, float) or not 0 <= value < math.inf:
                raise ValueError(f"{item.name} must be a finite non-negative number")
        if type(self.history_max_samples) is not int or self.history_max_samples < 1:
            raise ValueError("history_max_samples must be a positive integer")
        if not (0 < self.tent_hold_min_pitch <= self.tent_min_pitch < 90
                < self.tent_max_pitch <= self.tent_hold_max_pitch < 180):
            raise ValueError("tent hold range must include the upright entry range")
        if not 0 < self.tent_max_roll <= self.tent_hold_max_roll < 90:
            raise ValueError("invalid tent roll limits")
        if not (90 < self.stand_hold_min_flat <= self.stand_min_flat < 180
                and self.tent_max_pitch < self.stand_min_flat):
            raise ValueError("invalid or overlapping stand entry range")
        if not 0 < self.settle_max_angle_degrees < 90:
            raise ValueError("invalid stability angle")


DEFAULT_POLICY = PolicyConfig()


def geometry(
    vector: Sequence[float] | None,
) -> tuple[
    tuple[float, float, float], float, float | None, float, float
]:
    """Return ``(unit, magnitude, pitch, roll, flat)`` for an acceleration vector.

    *pitch* is ``None`` when the device is (almost) sideways, matching the
    historical definition.  Invalid input raises :class:`ValueError`; callers
    must never let malformed sensor data crash the state machine silently.
    """

    if vector is None:
        raise ValueError("invalid accelerometer sample")
    x, y, z = vector_components(vector)
    magnitude = math.hypot(x, y, z)
    if not math.isfinite(magnitude) or magnitude < 1e-6:
        raise ValueError("no gravity direction")
    unit = (x / magnitude, y / magnitude, z / magnitude)
    unit_x, unit_y, unit_z = unit
    horizontal = math.hypot(unit_y, unit_z)
    pitch = (
        math.degrees(math.atan2(-unit_y, -unit_z))
        if horizontal >= 0.05
        else None
    )
    roll = math.degrees(math.atan2(unit_x, horizontal))
    flat = math.degrees(math.acos(max(-1.0, min(1.0, -unit_z))))
    return unit, magnitude, pitch, roll, flat


def in_tent_zone(
    pitch: float | None, roll: float, config: PolicyConfig = DEFAULT_POLICY,
) -> bool:
    """True when ``(pitch, roll)`` lies in the documented tent zone."""

    return (
        pitch is not None
        and config.tent_min_pitch <= pitch <= config.tent_max_pitch
        and abs(roll) <= config.tent_max_roll
    )


def in_stand_zone(flat: float | None, config: PolicyConfig = DEFAULT_POLICY) -> bool:
    """True when ``flat`` lies in the documented stand zone."""

    return flat is not None and flat >= config.stand_min_flat


class _Origin(Enum):
    """Where the current posture sequence came from."""

    UNKNOWN = auto()
    LAPTOP = auto()
    NON_LAPTOP = auto()


@dataclass
class _SourceState:
    """Single source-of-truth for prompt and direct-entry decisions."""

    origin: _Origin = _Origin.UNKNOWN
    startup_pending: bool = True
    hardware_release_pending: bool = False
    tent_exit_at: float | None = None


class Policy:
    """Posture state machine fed by sensor samples and the hardware switch.

    The public contract is small: call :meth:`update` for every sample, read
    :attr:`mode`/``stable``, call :meth:`confirm`/:meth:`confirm_stand` for the
    posture prompts and
    :meth:`reset_after_suspend` after the machine wakes up.
    """

    def __init__(self, config: PolicyConfig | None = None) -> None:
        self.config = config if config is not None else DEFAULT_POLICY
        self._settle_max_cos = math.cos(math.radians(self.config.settle_max_angle_degrees))
        self.mode = MODE_DISABLED
        self.epoch = 0
        self.stable = False
        self.fresh = False
        self.hardware: bool | None = None
        # Samples expire by age and count.
        self.history: deque[
            tuple[float, tuple[float, float, float]]
        ] = deque(maxlen=self.config.history_max_samples)
        # Only valid samples can advance the freshness deadline.
        self.last_stamp: float | None = None
        self.last_geometry: (
            tuple[tuple[float, float, float], float, float | None, float, float]
            | None
        ) = None
        self.last_sample: (
            tuple[float, tuple[float, float, float]] | None
        ) = None
        self.stable_since: float | None = None
        # Entry/leave hysteresis timers.
        self.pending: str | None = None
        self.pending_since: float | None = None
        self.leave_since: float | None = None
        # The remembered physical source plus the tent re-entry grace.  Manual
        # mode selections are deliberately not part of this state: prompts and
        # direct entry follow the posture recognised by the sensor.
        self._source = _SourceState()

    # -- public state --------------------------------------------------------

    @property
    def posture_pending(self) -> bool:
        """A healthy hardware exit is waiting for a settled posture."""
        return (
            self.hardware is False and self.fresh
            and self.mode == MODE_DISABLED
            and self._source.hardware_release_pending
        )

    @property
    def current_geometry(self) -> tuple[float | None, float, float | None]:
        """Return the current smoothed pitch, roll and flat angle."""

        return self._classify()

    @property
    def pending_notification(self) -> int | None:
        """Epoch of the tent or stand confirmation prompt, or ``None``.

        The controller further gates this by ``manual == auto`` and the
        matching prompt setting; the policy only knows the posture itself.
        """

        return self.epoch if self.mode in (MODE_TENT_PROMPT, MODE_STAND_PROMPT) else None

    @property
    def pending_prompt(self) -> str | None:
        """Kind of confirmation prompt currently pending, if any."""

        if self.mode == MODE_TENT_PROMPT:
            return "tent"
        if self.mode == MODE_STAND_PROMPT:
            return "stand"
        return None

    @property
    def confirmation_ready(self) -> bool:
        """Whether the current prompt would be accepted right now.

        A prompt remains pending through the wider hold bands so small hinge
        movements do not restart the whole decision.  Notifications and UI
        controls must only advertise it while ``confirm``/``confirm_stand``
        would actually succeed; otherwise clicking can never change the mode
        and the same action is retried indefinitely.
        """

        if self.hardware is not False or not self.stable or self.last_geometry is None:
            return False
        # Both the latest sample and the smoothed pose must allow entry.
        _, _, pitch, roll, flat = self.last_geometry
        if self.mode == MODE_TENT_PROMPT and in_tent_zone(pitch, roll, self.config):
            pitch, roll, _ = self._classify()
            return in_tent_zone(pitch, roll, self.config)
        if self.mode == MODE_STAND_PROMPT and in_stand_zone(flat, self.config):
            return in_stand_zone(self._classify()[2], self.config)
        return False

    def confirm(self, epoch: int) -> bool:
        """Accept only a current, actionable tent prompt."""
        return self._confirm(epoch, MODE_TENT_PROMPT, MODE_TENT)

    def confirm_stand(self, epoch: int) -> bool:
        """Accept only a current, actionable stand prompt."""
        return self._confirm(epoch, MODE_STAND_PROMPT, MODE_STAND)

    def _confirm(self, epoch: int, prompt: str, mode: str) -> bool:
        if epoch != self.epoch or self.mode != prompt or not self.confirmation_ready:
            return False
        self._clear_timers()
        self._set_mode(mode)
        return True

    def adopt_next_stable_pose(self) -> None:
        """After the display wakes, settle once even if samples arrive late."""
        self._source.startup_pending = True

    def settle_explicit_mode(self) -> None:
        """Let a user-selected manual mode bypass the startup settle gate."""
        self._source.startup_pending = False

    def reset_after_suspend(self, *, adopt_first_pose: bool = True) -> None:
        """Discard stale readings and invalidate outstanding prompts.

        The device may have moved during sleep. Advancing the epoch prevents
        a delayed click from confirming the previous posture on wake.
        """

        self.epoch += 1
        self.mode = MODE_DISABLED
        self.hardware = None
        # Sleep invalidates the previous transition origin. Calibration also
        # clears samples, but still requires the normal laptop confirmation.
        self._source = _SourceState(
            origin=_Origin.UNKNOWN if adopt_first_pose else _Origin.LAPTOP,
            startup_pending=adopt_first_pose,
        )
        self._reset_all()

    def update(
        self,
        now: float,
        reading: SensorReading,
        hardware: bool | None,
        *,
        tent_enabled: bool = True,
        tent_prompt: bool = True,
        stand_prompt: bool = False,
    ) -> None:
        """Ingest one sample and advance the state machine.

        ``hardware`` is the (already debounced) physical tablet switch state:
        ``True`` (folded), ``False`` (not folded) or ``None`` (unknown).
        ``tent_enabled`` permits automatic tent recognition at all; when false,
        an established tent mode is left immediately and the tent pose is
        treated as laptop posture.  ``tent_prompt``/``stand_prompt`` ask for an
        explicit confirmation
        before entering the corresponding mode from laptop posture.  When a
        prompt is disabled, a stable candidate is accepted automatically and a
        pending prompt for that mode resolves on the next stable sample.

        A freshly constructed policy adopts its first stable posture as the
        startup baseline without prompting.  This covers a service restart
        while the device is already folded into tent or stand posture.
        """

        # Prune before any early return, including when the switch is unknown.
        self._prune(now)

        previous_hardware = self.hardware
        self.hardware = hardware
        if previous_hardware is True and hardware is not True:
            # Leaving hardware tablet mode: everything sampled before the fold
            # is meaningless, require a fresh stable run.  The switch may
            # release before the hinge reaches the tent zone, so remember the
            # physical tablet source until a settled laptop pose proves
            # otherwise.
            self._clear_run()
            self._source.origin = _Origin.NON_LAPTOP
            self._source.startup_pending = False
            self._source.hardware_release_pending = True
            self._set_mode(MODE_DISABLED)
        elif previous_hardware is not True and hardware is True:
            # Entering hardware tablet mode: the switch takes over.
            self._clear_run()

        self._ingest(reading)

        self.fresh = (
            self.last_stamp is not None
            and 0.0 <= now - self.last_stamp <= self.config.stale_seconds
        )
        self.stable = bool(
            self.fresh
            and self.stable_since is not None
            and self.last_stamp is not None
            # Polling a cached reading is not new evidence of a stable pose.
            and self.last_stamp - self.stable_since >= self.config.stable_seconds
        )

        if hardware is True:
            # Retain sample freshness but discard the smoothing history
            # so readings taken while folded cannot establish the next pose.
            self._clear_run()
            self._source.origin = _Origin.NON_LAPTOP
            self._source.startup_pending = False
            self._source.hardware_release_pending = False
            self._source.tent_exit_at = None
            self._set_mode(MODE_HARDWARE)
            return

        if hardware is None or not self.fresh or self.last_geometry is None:
            # An unknown switch suspends control immediately. Keep the last
            # valid geometry only while its own timestamp is still fresh.
            if not self.fresh or self.last_geometry is None:
                self._reset_all()
            else:
                self._clear_run()
            self._source.tent_exit_at = None
            self._set_mode(MODE_DISABLED)
            return

        pitch, roll, flat = self._classify()
        tent = tent_enabled and in_tent_zone(pitch, roll, self.config)
        stand = in_stand_zone(flat, self.config)
        laptop = flat is not None and flat < self.config.tent_hold_min_pitch
        if self._source.startup_pending:
            # A restart, unlock or resume has no trustworthy previous posture.
            # Keep the target unavailable until one posture becomes stable;
            # publishing an interim laptop target would rotate first and then
            # correct to tent/stand after the settle window.
            if not self.stable or flat is None:
                self._clear_timers()
                self._set_mode(MODE_DISABLED)
                return
            self._clear_timers()
            if laptop:
                self._source.origin = _Origin.LAPTOP
                self._set_mode(MODE_LAPTOP)
            else:
                self._source.origin = _Origin.NON_LAPTOP
                if tent:
                    self._set_mode(MODE_TENT)
                elif stand:
                    self._set_mode(MODE_STAND)
                else:
                    self._set_mode(MODE_LAPTOP)
            self._source.startup_pending = False
            return

        if (
            self.mode in (MODE_HARDWARE, MODE_DISABLED)
            and not self._source.hardware_release_pending
        ):
            self._set_mode(MODE_LAPTOP)

        if self.stable and laptop:
            self._source.origin = _Origin.LAPTOP
            self._source.tent_exit_at = None
        if not tent_enabled and self.mode in (MODE_TENT, MODE_TENT_PROMPT):
            # The preference is an explicit off switch, not another debounce:
            # leave the software takeover on this update even while the sensor
            # still reports the tent pose.
            self._set_mode(MODE_LAPTOP, now)
            self._clear_timers()
            self._source.tent_exit_at = None
        tent_hold = (
            tent_enabled
            and pitch is not None
            and self.config.tent_hold_min_pitch <= pitch <= self.config.tent_hold_max_pitch
            and abs(roll) <= self.config.tent_hold_max_roll
        )
        stand_hold = flat is not None and flat >= self.config.stand_hold_min_flat

        if self._source.hardware_release_pending:
            # The released switch says nothing about the new posture.  Keep
            # the decision unconfirmed until fresh samples settle, then adopt
            # that pose directly instead of applying a temporary laptop target
            # and starting a second entry debounce.
            if not self.stable or flat is None:
                return
            self._source.hardware_release_pending = False
            if stand:
                self._set_mode(MODE_STAND)
            elif tent:
                self._set_mode(MODE_TENT)
            else:
                self._set_mode(MODE_LAPTOP)
            self._clear_timers()
            return

        if self.mode == MODE_TENT_PROMPT and not tent_hold:
            # The prompt is only valid while the device still looks like a
            # tent; leaving the wide hold band invalidates it.
            self._set_mode(MODE_LAPTOP)
        if self.mode == MODE_STAND_PROMPT and not stand_hold:
            # Like the tent prompt, a stand prompt is only valid while the
            # device is still in the wider stand hold band.
            self._set_mode(MODE_LAPTOP)
        if self.mode == MODE_STAND_PROMPT and not stand_prompt:
            # Disabling the preference while a prompt is pending should apply
            # the normal automatic decision immediately, without requiring the
            # user to leave and re-enter stand posture.
            if self.stable and stand:
                self._set_mode(MODE_STAND, now)
                self._clear_timers()
        if self.mode == MODE_TENT_PROMPT and not tent_prompt:
            # Mirror the stand-prompt behavior: disabling the prompt means the
            # stable tent posture no longer needs confirmation.
            if self.stable and tent:
                self._set_mode(MODE_TENT, now)
                self._clear_timers()

        desired = self._desired_mode(
            now, tent=tent, stand=stand,
            tent_prompt=tent_prompt, stand_prompt=stand_prompt,
        )
        # Entry runs first: a pending software transfer prevents a temporary
        # laptop target, and a completed entry changes which hold band applies.
        self._advance_entry(now, desired)
        self._advance_leave(now, tent_hold=tent_hold, stand_hold=stand_hold)

    # -- internals -----------------------------------------------------------

    def _desired_mode(
        self,
        now: float,
        *,
        tent: bool,
        stand: bool,
        tent_prompt: bool,
        stand_prompt: bool,
    ) -> str | None:
        """Choose a candidate without changing the mode or its timers."""

        if stand:
            if self.mode == MODE_STAND_PROMPT:
                return MODE_STAND_PROMPT
            if (
                stand_prompt
                and self.mode == MODE_LAPTOP
                and self._source.origin is not _Origin.NON_LAPTOP
            ):
                # An explicit posture change from tent/stand already carries
                # intent; only the initial laptop-to-stand transition asks.
                return MODE_STAND_PROMPT
            return MODE_STAND
        if tent and self.mode not in (MODE_TENT, MODE_TENT_PROMPT):
            # Leaving a non-laptop posture for a stable tent posture is an
            # explicit posture change, so it does not need the laptop-mode
            # confirmation prompt.  A recent tent exit may only skip the
            # prompt while no settled laptop pose has superseded that source.
            if (
                not tent_prompt
                or self._source.origin is _Origin.NON_LAPTOP
                or self.mode == MODE_STAND_PROMPT
                or self._recent_tent_exit(now)
            ):
                return MODE_TENT
            return MODE_TENT_PROMPT
        return None

    def _advance_entry(self, now: float, desired: str | None) -> None:
        """Require stable sample evidence for the candidate's entry delay."""

        if self.stable and desired is not None and desired != self.mode:
            if self.pending != desired:
                self.pending = desired
                self.pending_since = self.last_stamp
            elif (
                self.pending_since is not None
                and self.last_stamp is not None
                and self.last_stamp - self.pending_since >= self.config.enter_seconds
            ):
                self._set_mode(desired, now)
                self._clear_timers()
        else:
            self.pending = None
            self.pending_since = None

    def _advance_leave(
        self, now: float, *, tent_hold: bool, stand_hold: bool,
    ) -> None:
        """Debounce departure while allowing a software transfer to finish."""

        if self.mode == MODE_TENT and not tent_hold:
            leave_seconds = self.config.tent_leave_seconds
        elif self.mode == MODE_STAND and not stand_hold:
            leave_seconds = self.config.stand_leave_seconds
        else:
            self.leave_since = None
            return

        if self.leave_since is None:
            self.leave_since = now
        # A stable alternative posture has its own entry timer. Releasing
        # through laptop in the meantime would briefly re-enable input.
        transferring = self.pending in (MODE_TENT, MODE_STAND)
        if self.stable and not transferring and now - self.leave_since >= leave_seconds:
            self._set_mode(MODE_LAPTOP, now)
            self._clear_timers()

    def _prune(self, now: float) -> None:
        window = self.config.history_seconds
        while self.history and now - self.history[0][0] > window:
            self.history.popleft()

    def _set_mode(self, mode: str, now: float | None = None) -> None:
        if self.mode == MODE_TENT and mode in (MODE_LAPTOP, MODE_STAND):
            # A settled laptop origin must not reopen the grace that its
            # sample just cleared.  Other posture exits keep the window;
            # hardware/D/reset transitions clear it instead.
            self._source.tent_exit_at = (
                now if self._source.origin is not _Origin.LAPTOP else None
            )
        elif mode == MODE_TENT:
            self._source.tent_exit_at = None
        if mode in (MODE_TENT, MODE_STAND):
            self._source.origin = _Origin.NON_LAPTOP
            self._source.startup_pending = False
        if mode != self.mode:
            self.epoch += 1
            self.mode = mode

    def _recent_tent_exit(self, now: float) -> bool:
        exit_at = self._source.tent_exit_at
        return exit_at is not None and (
            0.0 <= now - exit_at <= self.config.tent_reentry_seconds
        )

    def _clear_timers(self) -> None:
        self.pending = None
        self.pending_since = None
        self.leave_since = None

    def _clear_run(self) -> None:
        """Drop the stable-run evidence but keep the last valid geometry."""

        self.history.clear()
        self.last_sample = None
        self.stable_since = None
        self.stable = False
        self._clear_timers()

    def _reset_all(self) -> None:
        """Drop the stable-run evidence and the validity anchors as well."""

        self._clear_run()
        self.last_stamp = None
        self.last_geometry = None
        self.fresh = False

    def _ingest(self, reading: SensorReading) -> None:
        """Accept a sample only if it can contribute to posture detection.

        Rejected readings leave the last valid sample and stability timer intact.
        """

        stamp = reading.stamp
        try:
            if stamp is None or not math.isfinite(stamp):
                return
            sample = geometry(reading.vector)
        except (ValueError, TypeError, OverflowError):
            return
        unit, magnitude, _, _, _ = sample
        if not (MIN_MAGNITUDE <= magnitude <= MAX_MAGNITUDE):
            return
        if self.last_stamp is not None:
            if stamp <= self.last_stamp:
                # Duplicate or out-of-order report: not a new observation.
                return
            if stamp - self.last_stamp > self.config.stale_seconds:
                # Valid data resumed after a long hole: old evidence is
                # obsolete, start a fresh run.
                self._clear_run()
        if self.last_sample is None:
            self.history.clear()
            self.stable_since = None
        else:
            dot = sum(
                a * b for a, b in zip(unit, self.last_sample[1], strict=True)
            )
            if dot < self._settle_max_cos:
                # Orientation jump: rebuild the smoothing window from here.
                self.history.clear()
                self.stable_since = None
            elif self.stable_since is None:
                # The second sample of a consistent run anchors the run at the
                # previous sample, not at this one.
                self.stable_since = self.last_sample[0]
        self.history.append((stamp, unit))
        self.last_sample = (stamp, unit)
        self.last_stamp = stamp
        self.last_geometry = sample

    def _classify(self) -> tuple[float | None, float, float | None]:
        """Smooth the history and return ``(pitch, roll, flat)``."""

        if self.history:
            count = len(self.history)
            average = tuple(
                sum(sample[1][axis] for sample in self.history) / count
                for axis in range(3)
            )
        elif self.last_geometry is not None:
            average = self.last_geometry[0]
        else:
            # No retained evidence means there is nothing to classify.
            return None, 0.0, None
        try:
            _, _, pitch, roll, flat = geometry(average)
        except ValueError:
            # Rapid motion can cancel out to (almost) zero gravity; treat the
            # frame as unclassified instead of crashing the state machine.
            return None, 0.0, None
        return pitch, roll, flat
