#!/usr/bin/env python3
"""Verify that every translatable string is covered by the gettext catalogs.

The check is part of ``make check`` and uses only the Python standard library.

What is checked
---------------
* source scan: ``_('...')`` / ``_("...")`` and ``gettext(...)`` literals across
  the application package (``self._(...)`` included);
* catalog: every referenced msgid has a non-empty, non-fuzzy ``msgstr`` and
  keeps the same printf and brace-format placeholders; duplicate msgids are
  reported;
* catalog cleanliness: msgids that are no longer referenced are an error
  (``--allow-stale`` demotes this to a warning);
* parity: the Linux session and Windows UI error mappings cover the same protocol error
  codes and source msgids;
* desktop, WiX and polkit metadata have English, Simplified Chinese and
  Japanese labels where the format supports localization;
* ``po/POTFILES.in`` lists exactly the files that contain translatable
  strings.

Exit code: 0 when everything is fine, 1 otherwise.
"""

from __future__ import annotations

import argparse
import ast
import configparser
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from string import Formatter

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = Path("src/panasonic_posture")
POTFILES = Path("po/POTFILES.in")
CATALOGS = (Path("po/zh_CN.po"), Path("po/ja.po"))
PROTOCOL = Path("src/panasonic_posture/contracts.py")
PY_ERRORS = Path("src/panasonic_posture/linux/session/errors.py")
WINDOWS_UI_ERRORS = Path("src/panasonic_posture/windows/ui/pages.py")
DESKTOP_ENTRY = Path(
    "packaging/linux/desktop/work.mmoe.panasonic.PostureManager.desktop"
)
MSI_LOCALIZATION_DIR = Path("packaging/windows/msi")
POLKIT_POLICY = Path("packaging/linux/polkit/work.mmoe.panasonic.Posture.policy")
REQUIRED_INSTALLER_STRINGS = frozenset({
    "FeatureTitle",
    "ProductName",
    "ServiceDescription",
    "ServiceDisplayName",
    "ShortcutDescription",
    "LaunchFrontendText",
    "PostureInstallerFont",
})
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_LOCALIZED_COPY = {
    "zh_CN": re.compile(r"[\u3400-\u9fff]"),
    "ja": re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u3400-\u9fff]"),
}
_INSTALLER_LOCALES = {"zh-CN": "zh_CN", "ja-JP": "ja"}
_INSTALLER_NON_COPY_STRINGS = frozenset({"PostureInstallerFont"})

_PRINTF_PLACEHOLDER_RE = re.compile(r"%(?:\([^)]+\))?[a-zA-Z%]")


# ---------------------------------------------------------------------------
# Source scanning
# ---------------------------------------------------------------------------


def _literal_msgid(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call) or not node.args:
        return None
    match node.func:
        case ast.Name(id="_" | "gettext") | ast.Attribute(attr="_" | "gettext"):
            argument = node.args[0]
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                return argument.value
    return None


def extracted_msgids(tree: ast.Module) -> list[str]:
    return [text for node in ast.walk(tree) if (text := _literal_msgid(node)) is not None]


def placeholders(text: str) -> tuple[Counter[str], Counter[str]]:
    """Return printf and brace-format placeholders used by *text*."""

    printf = Counter(_PRINTF_PLACEHOLDER_RE.findall(text))
    braces = Counter(
        field_name
        for _, field_name, _, _ in Formatter().parse(text)
        if field_name is not None
    )
    return printf, braces


# ---------------------------------------------------------------------------
# PO parsing
# ---------------------------------------------------------------------------


@dataclass
class CatalogEntry:
    msgid: str = ""
    msgstr: str = ""
    fuzzy: bool = False
    line: int = 0


def parse_po(path: Path) -> tuple[list[CatalogEntry], list[str]]:
    entries: list[CatalogEntry] = []
    errors: list[str] = []
    entry = CatalogEntry()
    part = None

    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines() + [""], 1):
        line = raw.strip()
        # A new entry can follow an empty translation without a blank line.
        if not line or (part is not None and line.startswith(("#", "msgid "))):
            if entry.msgid:
                entries.append(entry)
            entry = CatalogEntry()
            part = None
        if not line:
            continue
        if line.startswith("#"):
            if line.startswith("#,") and "fuzzy" in map(str.strip, line[2:].split(",")):
                entry.fuzzy = True
            continue
        if line.startswith("msgid "):
            entry.line = number
            part = "msgid"
            line = line[6:]
        elif line.startswith("msgstr ") and part == "msgid":
            part = "msgstr"
            line = line[7:]
        elif part is None or not line.startswith('"'):
            errors.append(f"{path}:{number}: unexpected line {line[:40]!r}")
            continue
        try:
            value = ast.literal_eval(line)
        except (SyntaxError, ValueError):
            value = None
        if not line.startswith('"') or not line.endswith('"') or not isinstance(value, str):
            errors.append(f"{path}:{number}: malformed {part} line")
        elif part == "msgid":
            entry.msgid += value
        else:
            entry.msgstr += value
    return entries, errors


def _error_codes(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "ErrorCode":
            continue
        for item in node.body:
            match item:
                case ast.Assign(targets=[ast.Name(id=name)], value=ast.Constant(value=str())):
                    names.add(name)
    return names


def _error_mapping(tree: ast.Module) -> dict[str, str]:
    messages = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            match key:
                case ast.Attribute(value=ast.Name(id="ErrorCode"), attr=code):
                    if (msgid := _literal_msgid(value)) is not None:
                        messages[code] = msgid
    return messages


def _check_desktop_metadata(errors: list[str]) -> None:
    path = REPO_ROOT / DESKTOP_ENTRY
    if not path.is_file():
        errors.append(f"missing desktop entry {DESKTOP_ENTRY}")
        return
    parser = configparser.RawConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    try:
        with path.open(encoding="utf-8") as stream:
            parser.read_file(stream)
    except (configparser.Error, OSError) as error:
        errors.append(f"{DESKTOP_ENTRY}: cannot parse desktop entry: {error}")
        return
    section = "Desktop Entry"
    if not parser.has_section(section):
        errors.append(f"{DESKTOP_ENTRY}: missing [{section}]")
        return
    for key in ("Name", "Comment", "Keywords"):
        if not parser.get(section, key, fallback="").strip():
            errors.append(f"{DESKTOP_ENTRY}: missing {key}")
        for locale, pattern in _LOCALIZED_COPY.items():
            localized_key = f"{key}[{locale}]"
            value = parser.get(section, localized_key, fallback="")
            if not pattern.search(value):
                errors.append(f"{DESKTOP_ENTRY}: missing localized copy for {localized_key}")


def _check_installer_metadata(errors: list[str]) -> None:
    directory = REPO_ROOT / MSI_LOCALIZATION_DIR
    files = sorted(directory.glob("Setup.*.wxl"))
    if not files:
        errors.append(f"missing MSI localization files in {MSI_LOCALIZATION_DIR}")
        return
    cultures: dict[str, dict[str, str]] = {}
    for path in files:
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as error:
            errors.append(f"{path.relative_to(REPO_ROOT)}: cannot parse: {error}")
            continue
        culture = root.get("Culture", "")
        strings = {
            element.get("Id", ""): element.get("Value", "")
            for element in root
            if element.tag.endswith("String")
        }
        if culture in cultures:
            errors.append(f"{path.relative_to(REPO_ROOT)}: duplicate culture {culture}")
            continue
        cultures[culture] = strings

    required_cultures = {"en-US", *_INSTALLER_LOCALES}
    missing_cultures = sorted(required_cultures - set(cultures))
    if missing_cultures:
        errors.append(f"MSI localizations missing cultures: {missing_cultures}")
    if not cultures:
        return
    expected_ids = set(cultures.get("en-US", next(iter(cultures.values()))))
    for culture, strings in cultures.items():
        ids = set(strings)
        if ids != expected_ids:
            errors.append(
                f"MSI localization {culture} has mismatched string IDs: "
                f"missing={sorted(expected_ids - ids)} "
                f"extra={sorted(ids - expected_ids)}"
            )
        missing = sorted(REQUIRED_INSTALLER_STRINGS - ids)
        if missing:
            errors.append(f"MSI localization {culture} misses strings: {missing}")
        for key, value in strings.items():
            if not value.strip():
                errors.append(f"MSI localization {culture} has empty {key}")
        if culture in _INSTALLER_LOCALES:
            pattern = _LOCALIZED_COPY[_INSTALLER_LOCALES[culture]]
            untranslated = sorted(
                key for key, value in strings.items()
                if key not in _INSTALLER_NON_COPY_STRINGS and value and not pattern.search(value)
            )
            if untranslated:
                errors.append(
                    f"MSI localization {culture} has no localized copy for: {untranslated}"
                )


def _check_polkit_metadata(errors: list[str]) -> None:
    path = REPO_ROOT / POLKIT_POLICY
    if not path.is_file():
        errors.append(f"missing polkit policy {POLKIT_POLICY}")
        return
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as error:
        errors.append(f"{POLKIT_POLICY}: cannot parse: {error}")
        return
    for name in ("description", "message"):
        elements = list(root.iter(name))
        source = next(
            (element for element in elements if _XML_LANG not in element.attrib),
            None,
        )
        if source is None or not "".join(source.itertext()).strip():
            errors.append(f"{POLKIT_POLICY}: missing English {name}")
        for locale, pattern in _LOCALIZED_COPY.items():
            if not any(
                element.get(_XML_LANG) == locale and pattern.search("".join(element.itertext()))
                for element in elements
            ):
                errors.append(f"{POLKIT_POLICY}: missing {locale} {name}")


# ---------------------------------------------------------------------------
# Main check
# ---------------------------------------------------------------------------


def run(allow_stale: bool = False) -> int:
    errors: list[str] = []
    warnings: list[str] = []

    # 1. sources -----------------------------------------------------------
    occurrences: set[str] = set()
    files_with_strings: set[str] = set()
    codes: set[str] = set()
    mappings: dict[Path, dict[str, str]] = {PY_ERRORS: {}, WINDOWS_UI_ERRORS: {}}
    for path in sorted((REPO_ROOT / SOURCE_ROOT).rglob("*.py")):
        relative = path.relative_to(REPO_ROOT)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeError) as error:
            errors.append(f"{relative}: cannot scan translatable strings: {error}")
            continue
        if relative == PROTOCOL:
            codes = _error_codes(tree)
        if relative in mappings:
            mappings[relative] = _error_mapping(tree)
        if msgids := extracted_msgids(tree):
            occurrences.update(msgids)
            files_with_strings.add(relative.as_posix())
    if not occurrences:
        errors.append("no translatable strings were found; source scan is broken")

    # 2. catalogs ----------------------------------------------------------
    total_translated = 0
    for catalog_path in CATALOGS:
        full_path = REPO_ROOT / catalog_path
        if not full_path.is_file():
            errors.append(f"missing translation catalog {catalog_path}")
            continue
        entries, parse_errors = parse_po(full_path)
        errors.extend(parse_errors)
        seen: Counter[str] = Counter(entry.msgid for entry in entries)
        duplicates = sorted(msgid for msgid, count in seen.items() if count > 1)
        if duplicates:
            errors.append(f"{catalog_path}: duplicate msgids: {duplicates}")
        catalog = {entry.msgid: entry for entry in entries}
        translated = 0
        for msgid in sorted(occurrences):
            entry = catalog.get(msgid)
            if entry is None:
                errors.append(f"{catalog_path}: missing translation for {msgid!r}")
                continue
            if entry.fuzzy:
                errors.append(f"{catalog_path}:{entry.line}: fuzzy entry for {msgid!r}")
            if not entry.msgstr:
                errors.append(f"{catalog_path}:{entry.line}: empty msgstr for {msgid!r}")
                continue
            try:
                source_placeholders = placeholders(msgid)
                translated_placeholders = placeholders(entry.msgstr)
            except ValueError as error:
                errors.append(
                    f"{catalog_path}:{entry.line}: malformed placeholders: {error}"
                )
            else:
                if source_placeholders != translated_placeholders:
                    errors.append(
                        f"{catalog_path}:{entry.line}: "
                        f"placeholders differ for {msgid!r}"
                    )
            translated += 1
        stale = sorted(set(catalog) - occurrences)
        if stale:
            message = f"{catalog_path}: {len(stale)} unreferenced msgid(s): {stale}"
            if allow_stale:
                warnings.append(message)
            else:
                errors.append(message + " (use --allow-stale to permit)")
        total_translated += translated
        print(
            f"i18n: {len(occurrences)} msgids referenced, "
            f"{translated} translated in {catalog_path}, "
            f"{len(stale)} unreferenced"
        )

    # 3. POTFILES ----------------------------------------------------------
    potfiles_path = REPO_ROOT / POTFILES
    if not potfiles_path.is_file():
        errors.append(f"missing {POTFILES}")
    else:
        listed = [
            line.strip()
            for line in potfiles_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for entry in listed:
            if not (REPO_ROOT / entry).is_file():
                errors.append(f"{POTFILES}: listed file does not exist: {entry}")
        missing = sorted(files_with_strings - set(listed))
        if missing:
            errors.append(f"{POTFILES}: missing files with translatable strings: {missing}")
        unused = sorted(set(listed) - files_with_strings)
        if unused:
            errors.append(f"{POTFILES}: listed but no translatable strings: {unused}")

    # 4. error code parity -------------------------------------------------
    if not codes:
        errors.append(f"{PROTOCOL}: cannot read the ErrorCode constants")
    for path, mapping in mappings.items():
        if mapping.keys() != codes:
            errors.append(
                f"{path} mapping does not cover exactly protocol.ErrorCode: "
                f"missing={sorted(codes - mapping.keys())} "
                f"unknown={sorted(mapping.keys() - codes)}"
            )
    python_mapping = mappings[PY_ERRORS]
    windows_ui_mapping = mappings[WINDOWS_UI_ERRORS]
    if python_mapping != windows_ui_mapping:
        errors.append(
            "Linux session and Windows UI error mappings use different source msgids: "
            f"python_only={sorted(set(python_mapping.items()) - set(windows_ui_mapping.items()))} "
            f"windows_only={sorted(set(windows_ui_mapping.items()) - set(python_mapping.items()))}"
        )

    # 5. platform metadata ------------------------------------------------
    _check_desktop_metadata(errors)
    _check_installer_metadata(errors)
    _check_polkit_metadata(errors)

    # 6. report ------------------------------------------------------------
    for warning in warnings:
        print(f"i18n warning: {warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"i18n error: {error}", file=sys.stderr)
        print(f"i18n checks failed ({len(errors)} error(s))", file=sys.stderr)
        return 1
    print(
        f"i18n checks passed: {len(occurrences)} msgids, "
        f"{total_translated} translated, 0 missing, 0 fuzzy"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-stale",
        action="store_true",
        help="only warn about catalog entries that are no longer referenced",
    )
    arguments = parser.parse_args(argv)
    return run(allow_stale=arguments.allow_stale)


if __name__ == "__main__":
    sys.exit(main())
