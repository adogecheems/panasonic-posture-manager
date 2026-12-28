"""Pure presentation decisions over already validated service snapshots."""
from enum import StrEnum

POSES = frozenset({'laptop', 'tent', 'stand', 'tablet'})


def notice_token(state: dict | None) -> tuple | None:
    if state is None:
        return None
    return state.get('instance'), state.get('pending_notification'), state.get('pending_prompt')


def notice_confirmable(state: dict | None, notice: tuple | None) -> bool:
    """A clicked notice is only actionable while its exact snapshot is current."""
    return bool(
        state and notice is not None and notice_token(state) == notice
        and state.get('supported') and state.get('session_connected')
        and not state.get('error_code') and state.get('hardware') is False
        and notice[2] in ('tent', 'stand')
    )


def displayed_pose(state: dict) -> str:
    pose = _selected_pose(state)
    # An absent switch can still allow a software laptop target. Neither
    # its display receipt nor a prompt's fallback proves an open hinge.
    if (pose == 'laptop' and state.get('manual') == 'auto'
            and (state.get('hardware') is None or state.get('hardware_status') == 'absent')
            and (state.get('target') or {}).get('mode') in ('laptop', 'unavailable')):
        return 'unknown'
    return pose


def _selected_pose(state: dict) -> str:
    if state.get('hardware') is True:
        # Hardware slate mode is authoritative even if the accelerometer pose
        # is flat or stale while the device is folded.
        return 'tablet'
    if (
        state.get('manual') == 'auto'
        and state.get('pending_notification') is not None
        and state.get('pending_prompt') in ('tent', 'stand')
    ):
        # A detected fold is only a prompt request until the user confirms it.
        # Keep the last confirmed target visible instead of presenting an
        # unaccepted tent or stand as the current mode.
        applied = (state.get('applied') or {}).get('mode')
        if applied == 'hardware':
            return 'tablet'
        return applied if applied in POSES else 'laptop'
    pose = state.get('pose')
    if state.get('manual') == 'auto' and pose in POSES:
        # The current-posture page describes the recognized physical posture.
        # Applied mode may still be the previous target while the bounded
        # display transaction settles, and must not relabel the device.
        return pose
    applied = (state.get('applied') or {}).get('mode')
    if applied == 'hardware':
        return 'tablet'
    if applied in POSES:
        return applied
    manual = state.get('manual')
    if not state.get('error_code') and manual in POSES and (state.get('target') or {}).get('mode') == manual:
        return manual
    return pose if pose in POSES else 'unknown'


class Detail(StrEnum):
    NONE = ''
    DISCONNECTED = 'disconnected'
    ERROR = 'error'
    SESSION = 'session'
    UNSUPPORTED = 'unsupported'
    FOLD = 'fold'
    SWITCH = 'switch'
    SENSOR = 'sensor'
    SLOW = 'slow'
    COMPATIBLE = 'compatible'


class PostureModel:
    """Keep the last drawing and one generation-scoped two-second deadline."""

    def __init__(self) -> None:
        self.state: dict | None = None
        self.pose = 'unknown'
        self.transition: tuple | None = None
        self.deadline: float | None = None
        self.slow = False

    def update(self, state: dict, now: float) -> None:
        self.state = state
        mode = state['target']['mode']
        pending = (not state['error_code'] and state['session_connected']
                   and state['supported'] and mode != 'unavailable'
                   and (state['applied'] or {}).get('mode') != mode)
        key = (state['instance'], state['generation'], mode) if pending else None
        if key != self.transition:
            self.transition = key
            self.deadline = now + 2 if pending else None
            self.slow = False
        pose = displayed_pose(state)
        # Keep the drawing through transient unclassified sensor frames
        # only while the physical switch is still available.
        if pose != 'unknown' or state['hardware_status'] != 'ok':
            self.pose = pose
        self.advance(now)

    def advance(self, now: float) -> None:
        self.slow = self.deadline is not None and now >= self.deadline

    def disconnect(self) -> None:
        self.state = None
        self.transition = None
        self.deadline = None
        self.slow = False

    @property
    def can_return_auto(self) -> bool:
        return bool(self.state and self.state['supported']
                    and self.state['manual'] in POSES
                    and self.state['hardware'] is not True)

    @property
    def detail(self) -> Detail:
        state = self.state
        if state is None:
            return Detail.DISCONNECTED
        if state['error_code']:
            return Detail.ERROR
        if self.pose == 'unknown' and state['supported'] and state['hardware_status'] == 'absent':
            return Detail.FOLD
        if not state['session_connected']:
            return Detail.SESSION
        if not state['supported']:
            return Detail.UNSUPPORTED
        if state['target']['mode'] == 'unavailable':
            if state['hardware'] is None:
                return Detail.SWITCH
            if state['sensor_error'] or state['sensor_source'] == 'starting':
                return Detail.SENSOR
            return Detail.NONE
        if self.slow:
            return Detail.SLOW
        return Detail.COMPATIBLE if state['support_tier'] == 'compatible' else Detail.NONE
