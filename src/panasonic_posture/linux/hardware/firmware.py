"""Recognize a narrow, verifiable VGBS data path without executing AML.

An EC address is not a portable device identifier. Require the same field
to feed the physical getter and the Intel HID laptop flag. Unknown AML
encodings deliberately leave the standard switch as the sole source.
"""
from __future__ import annotations

from collections.abc import Iterator
import re
from pathlib import Path

EC_OFFSET = 0xB4
LAPTOP_BIT = 0x02
_NAME = rb'[A-Z_][A-Z0-9_]{3}'
_MAX_BYTES = 8 * 1024 * 1024


def _length(data: bytes, pos: int) -> tuple[int, int]:
    """ACPI PkgLength, also used for bit counts in a FieldList."""
    lead = data[pos]
    count = lead >> 6
    if count and lead & 0x30:
        raise ValueError("reserved length bits")
    length = lead & (15 if count else 63)
    for i in range(count):
        length |= data[pos + 1 + i] << (4 + 8 * i)
    return pos + 1 + count, length


def _packages(data: bytes, op: bytes, name: bytes) -> Iterator[bytes]:
    # Check the enclosing package boundary before interpreting any bytes.
    for match in re.finditer(re.escape(op) + rb'(?=.{1,4}' + re.escape(name) + rb')', data, re.S):
        pos = match.end()
        start, size = _length(data, pos)
        if data.startswith(name, start):
            end = pos + size
            if not start + len(name) < end <= len(data):
                raise ValueError("invalid AML package")
            yield data[start + len(name):end]


def _unique(tables: list[bytes], op: bytes, name: bytes) -> bytes:
    body, = (body for table in tables for body in _packages(table, op, name))
    return body


def _method(tables: list[bytes], name: bytes) -> bytes:
    return _unique(tables, b'\x14', name)


def _field_matches(tables: list[bytes], field: bytes) -> bool:
    # OperationRegion (region, EmbeddedControl, Zero, 0xff)
    regions = [(table, match.group(1)) for table in tables for match in re.finditer(
        rb'\x5b\x80(' + _NAME + rb')\x03\x00\x0a\xff', table)]
    (table, region), = regions
    matches = []
    for body in _packages(table, b'\x5b\x81', region):
        if field not in body:
            continue
        pos, bit = 1, 0  # Skip FieldFlags.
        while pos < len(body):
            if body[pos] == 0:  # ReservedField
                name = b''
                pos += 1
            elif body[pos] in (1, 3):  # AccessField / ExtendedAccessField
                pos += 3 if body[pos] == 1 else 4
                continue
            else:
                name = body[pos:pos + 4]
                if not re.fullmatch(_NAME, name):
                    return False
                pos += 4
            pos, width = _length(body, pos)
            if name == field:
                matches.append((bit, width))
            bit += width
    return matches == [(EC_OFFSET * 8, 8)]


# The first VGBS call initializes laptop flag 6 from a zero-argument
# getter. Both branches must feed the same updater, with opposite values.
_INITIALIZE = re.compile(
    rb'\x08\xa0\x4e\x07\x93(?P<once>' + _NAME + rb')\x00'
    rb'\x70(?P<getter>' + _NAME + rb')\x60'
    rb'\xa0\x16\x93\x60\x01\x7d(?P<flags>' + _NAME + rb')\x0a\x08(?P=flags)'
    rb'(?P<update>' + _NAME + rb')\x0a\x06\x01'
    rb'\xa1\x1a\x7b(?P=flags)\x0e\xf7\xff{7}(?P=flags)(?P=update)\x0a\x06\x00'
    rb'\x70(?P=getter)\x60'
    rb'\xa0\x16\x93\x60\x01\x7d(?P=flags)\x0a\x10(?P=flags)(?P=update)\x0a\x07\x01'
    rb'\xa1\x1a\x7b(?P=flags)\x0e\xef\xff{7}(?P=flags)(?P=update)\x0a\x07\x00'
    rb'\x70\x01(?P=once)\xa4(?P<result>' + _NAME + rb')')


def _matches(tables: list[bytes], hid: bytes, ec_path: bytes) -> bool:
    # The driver's _DSM must dispatch to this controller's VGBS, not
    # another device's identically named method.
    segments = ec_path.removeprefix(b'\\').split(b'.')
    if not 3 <= len(segments) < 32 or not all(re.fullmatch(_NAME, s) for s in segments):
        return False
    ec = segments[-1]
    device = _unique(tables, b'\x5b\x82', hid)
    controller = _unique(tables, b'\x5b\x82', ec)
    dispatch = _method([device], b'_DSM')
    absolute = b'\\/' + bytes([len(segments) + 1]) + b''.join(segments) + b'VGBS'
    relative = b'^^/' + bytes([len(segments)]) + b''.join(segments[1:]) + b'VGBS'
    if absolute not in dispatch and relative not in dispatch:
        return False
    # Firmware may reopen the EC's ACPI scope after declaring the device.
    scope = b'/' + bytes([len(segments)]) + b''.join(segments)
    scopes = [controller]
    for table in tables:
        scopes.extend(_packages(table, b'\x10', scope))
        scopes.extend(_packages(table, b'\x10', b'\\' + scope))
    code = _method(tables, b'VGBS')
    if code != _method(scopes, b'VGBS'):
        return False
    query = _INITIALIZE.fullmatch(code)
    if not query:
        return False
    # Local0 = 1 << Arg0. Set or clear that bit in the returned bitmap.
    result = query['result']
    update = _method(tables, query['update'])
    if update != _method(scopes, query['update']) or update != (
        b'\x0a\x79\x01\x68\x60\xa0\x0c\x69\x7d' + result + b'\x60' + result
        + b'\xa1\x0d\x7b' + result + b'\x80\x60\x00' + result
    ):
        return False
    # The early firmware read and the normal EC field must agree. The
    # final expression is (Local0 & 2) >> 1, with no inversion.
    code = _method(tables, query['getter'])
    if code != _method([controller], query['getter']):
        return False
    getter = re.fullmatch(
        rb'\x08\xa0\x1c\x93' + _NAME + rb'\x00\x70' + _NAME + rb'\x0a'
        + bytes([EC_OFFSET]) + rb'\x60\xa0\x0c\x93\x60\x0c\xff{4}\x70\x0a\x02\x60'
        rb'\xa1\x07\x70(' + _NAME + rb')\x60\x7a\x7b\x60\x0a'
        + bytes([LAPTOP_BIT]) + rb'\x00\x01\x60\xa4\x60', code)
    return bool(getter and _field_matches([controller], getter[1]))


def supports_fold(root: Path, hid: bytes, ec: bytes) -> bool:
    """Validate the installed tables, including any dynamically loaded SSDTs."""
    tables = []
    remaining = _MAX_BYTES
    try:
        paths = [root / 'DSDT']
        for directory in (root, root / 'dynamic'):
            if directory == root or directory.exists():
                paths.extend(p for p in directory.iterdir() if p.name.startswith('SSDT'))
        for path in paths:
            with path.open('rb') as stream:
                data = stream.read(remaining + 1)
            if (not 36 <= len(data) <= remaining or data[:4] != path.name[:4].encode()
                    or int.from_bytes(data[4:8], 'little') != len(data) or sum(data) % 256):
                return False
            remaining -= len(data)
            tables.append(data[36:])
        return _matches(tables, hid, ec)
    except (OSError, IndexError, ValueError):
        return False
