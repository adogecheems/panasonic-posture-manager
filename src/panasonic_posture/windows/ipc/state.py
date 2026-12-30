"""Complete StateSnapshot v2 decoding shared by Windows transports."""
import json

from panasonic_posture.model import StateSnapshot, Target
from panasonic_posture.snapshot_codec import parse_snapshot_data

_STATE_FIELDS = frozenset(StateSnapshot().to_dict())
_TARGET_FIELDS = frozenset(Target().to_dict())


def parse_complete_snapshot(value: object, *, incomplete: str = 'incomplete state') -> StateSnapshot:
    if (not isinstance(value, dict) or not _STATE_FIELDS <= value.keys() or
            type(value.get('version')) is not int):
        raise ValueError(incomplete)
    try:
        state = parse_snapshot_data(value)
        # The shared parser validates all known fields. Unknown extensions
        # are ignored there, but must still be valid, finite JSON.
        if (len(value) != len(_STATE_FIELDS) or
                not value['target'].keys() <= _TARGET_FIELDS or
                state.applied is not None and not value['applied'].keys() <= _TARGET_FIELDS):
            json.dumps(value, allow_nan=False)
        return state
    except (ValueError, TypeError, RecursionError) as error:
        raise ValueError('invalid state fields') from error


def parse_hardware_release_pose(value: object) -> str | None:
    if value is None:
        return None
    if value in ('tent', 'stand'):
        return value
    raise ValueError('invalid hardware release pose')
