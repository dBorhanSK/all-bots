# -*- coding: utf-8 -*-
import unittest

from moderation import contains_link, detect_prohibited, normalize_text


class ModerationTests(unittest.TestCase):
    def test_be_gheyrati_and_namoosi_terms_are_flagged(self):
        phrases = (
            "تو بی غیرتی", "بی‌غیرت", "بیغیرتی", "بی ناموس", "بی‌ناموسی",
            "غیرت نداری", "غیرتت نیست", "بیییغییررت", "بی غیرتا",
            "بی.غیرت", "ب ی غ ی ر ت", "بی‌غیرته",
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(detect_prohibited(phrase))

    def test_other_generic_insults_are_not_flagged(self):
        for phrase in (
            "بی حیا", "بی ادبی", "بی شخصیت", "بی شرف", "بی وجدان",
            "بی فرهنگ", "بی عرضه", "بی عفت", "بی آبرو", "بی تربیت",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(detect_prohibited(phrase))

    def test_lone_be_prefix_is_not_flagged(self):
        for phrase in ("بی", "بی تو", "بی نظیر", "بی دلیل", "بدون مشکل", "بیرون خانه"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(detect_prohibited(phrase))

    def test_family_discussion_examples_are_flagged(self):
        phrases = (
            "بیا راجب مادرت یا خواهرت صحبت کنیم",
            "می‌خوام درباره خواهرت حرف بزنم",
            "بیا در مورد مادرت گپ بزنیم",
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(detect_prohibited(phrase))

    def test_sexual_content_without_family_is_allowed(self):
        self.assertIsNone(detect_prohibited("این فقط یک گیف سکسی است"))
        self.assertIsNone(detect_prohibited("استیکر محتوای جنسی دارد"))
        self.assertIsNone(detect_prohibited("بحث رابطه جنسی عمومی"))

    def test_family_sexual_or_slur_content_is_flagged(self):
        phrases = (
            "رابطه جنسی با خواهرت", "رابطه جنسی با مادرم",
            "با خواهرش سکس کنم", "با مادرت سکس کنم",
            "مامانت سکسیه", "مادرجنده", "خواهرجنده", "مادر جنده",
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(detect_prohibited(phrase))

    def test_ordinary_family_discussion_about_sex_is_not_automatically_flagged(self):
        self.assertIsNone(detect_prohibited("مادرم امروز درباره رابطه جنسی در کلاس تحقیق کرد"))
        self.assertIsNone(detect_prohibited("خواهرم کتاب آموزشی درباره سلامت جنسی خرید"))

    def test_normal_family_references_are_not_flagged(self):
        self.assertIsNone(detect_prohibited("مادرم امروز به مدرسه رفت"))
        self.assertIsNone(detect_prohibited("برای درس درباره خانواده تحقیق دارم"))
        self.assertIsNone(detect_prohibited("خواهرم کتاب خرید"))

    def test_custom_terms(self):
        self.assertIsNotNone(detect_prohibited("این عبارت خاص", extra_terms={"عبارت خاص"}))
        self.assertIsNone(detect_prohibited("این عبارت خاص", extra_terms=set()))

    def test_links(self):
        self.assertTrue(contains_link("لینک من https://example.com"))
        self.assertTrue(contains_link("t.me/mychannel"))
        self.assertTrue(contains_link("پروفایل @my_channel"))
        self.assertTrue(contains_link("my-site.example"))
        self.assertFalse(contains_link("این فقط یک متن معمولی است"))

    def test_normalization(self):
        _readable, compact = normalize_text("بـی‌غیــرت")
        self.assertIn("بیغیرت", compact)


if __name__ == "__main__":
    unittest.main(verbosity=2)
