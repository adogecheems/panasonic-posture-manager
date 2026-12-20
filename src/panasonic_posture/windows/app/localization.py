"""Windows language-ID mapping for the shared localization catalog."""

from panasonic_posture.localization import JAPANESE_CATALOG, SIMPLIFIED_CHINESE_CATALOG

_SIMPLIFIED_CHINESE_LANGUAGE_IDS = frozenset({0x0004, 0x0804, 0x1004})
_JAPANESE_LANGUAGE_IDS = frozenset({0x0011, 0x0411})


def windows_catalog_language(language_id: int) -> str:
    """Map a Windows LANGID to the project language used by the UI."""

    if language_id in _SIMPLIFIED_CHINESE_LANGUAGE_IDS:
        return SIMPLIFIED_CHINESE_CATALOG
    if language_id in _JAPANESE_LANGUAGE_IDS:
        return JAPANESE_CATALOG
    return "en"


__all__ = ["windows_catalog_language"]
