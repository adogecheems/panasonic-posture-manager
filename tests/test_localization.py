"""Resolve the user's locale and respect language fallback order."""

import unittest

from panasonic_posture.localization import catalog_language, catalog_languages, environment_languages


class LocalizationTests(unittest.TestCase):
    def test_language_variants_select_only_their_own_catalog(self):
        for expected, tags in (
            ("ja", ("ja", "ja-JP", "ja_JP.UTF-8", "JA_jp")),
            ("zh_CN", ("zh", "zh_CN.UTF-8", "zh-Hans", "zh-Hans-CN", "zh-SG")),
            (None, ("zh_TW.UTF-8", "zh-HK", "zh-Hant", "zh-Hant-CN", "zh-MO")),
        ):
            for tag in tags:
                with self.subTest(tag=tag):
                    self.assertEqual(catalog_language(tag), expected)

    def test_language_order_prevents_unwanted_simplified_chinese_fallback(self):
        environment = {"LANGUAGE": "zh_TW:zh_CN:en", "LC_ALL": "ja_JP.UTF-8"}
        self.assertEqual(catalog_languages(environment_languages(environment)), ("en",))
        self.assertEqual(catalog_languages(("zh_CN", "zh_TW", "en")), ("zh_CN", "en"))
        self.assertEqual(catalog_languages(("ja-JP", "ja", "en")), ("ja", "en"))
