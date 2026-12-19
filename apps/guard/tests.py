# -*- coding: utf-8 -*-
import unittest

from moderation import contains_link, detect_prohibited, normalize_text


class ModerationTests(unittest.TestCase):
    def test_only_be_gheyrati_family_of_insults_is_flagged(self):
        for phrase in (
            "تو بی غیرتی", "بی‌غیرت", "بیغیرتی", "بی ناموس", "بی‌ناموسی",
            "غیرت نداری", "غیرتت نیست", "غیرتت نیست", "بیییغییررت", "بی غیرتا",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(detect_prohibited(phrase))

    def test_unrelated_general_insults_are_not_flagged(self):
        for phrase in (
            "بی حیا", "بی ادبی", "بی شخصیت", "بی شرف", "بی وجدان",
            "بی فرهنگ", "بی عرضه", "بی عفت", "بی آبرو", "بی تربیت",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(detect_prohibited(phrase))

    def test_spacing_and_stretched_letters(self):
        self.assertIsNotNone(detect_prohibited("ب ی غ ی ر ت"))
        self.assertIsNotNone(detect_prohibited("بیییغییررت"))

    def test_family_discussion_examples(self):
        self.assertIsNotNone(detect_prohibited("بیا راجب مادرت یا خواهرت صحبت کنیم"))
        self.assertIsNotNone(detect_prohibited("می‌خوام درباره خواهرت حرف بزنم"))

    def test_sexual_content_without_family_is_allowed(self):
        self.assertIsNone(detect_prohibited("این فقط یک گیف سکسی است"))
        self.assertIsNone(detect_prohibited("استیکر محتوای جنسی دارد"))
        self.assertIsNone(detect_prohibited("بحث رابطه جنسی عمومی"))

    def test_family_sexual_content_is_flagged(self):
        self.assertIsNotNone(detect_prohibited("رابطه جنسی با خواهرت"))
        self.assertIsNotNone(detect_prohibited("رابطه جنسی با مادرم"))
        self.assertIsNotNone(detect_prohibited("با خواهرش سکس کنم"))
        self.assertIsNotNone(detect_prohibited("با مادرت سکس کنم"))
        self.assertIsNotNone(detect_prohibited("مادرجنده"))
        self.assertIsNotNone(detect_prohibited("خواهرجنده"))

    def test_normal_family_references_are_not_flagged(self):
        self.assertIsNone(detect_prohibited("مادرم امروز به مدرسه رفت"))
        self.assertIsNone(detect_prohibited("برای درس درباره خانواده تحقیق دارم"))
        self.assertIsNone(detect_prohibited("خواهرم کتاب خرید"))

    def test_normal_words_starting_with_be_are_not_flagged(self):
        self.assertIsNone(detect_prohibited("بی نهایت عدد بزرگی است"))
        self.assertIsNone(detect_prohibited("این فایل بدون مشکل اجرا می‌شود"))
        self.assertIsNone(detect_prohibited("این کار بی نظیر بود"))

    def test_links(self):
        self.assertTrue(contains_link("لینک من https://example.com"))
        self.assertTrue(contains_link("t.me/mychannel"))
        self.assertTrue(contains_link("پروفایل @my_channel"))
        self.assertTrue(contains_link("my-site.example"))
        self.assertFalse(contains_link("این فقط یک متن معمولی است"))

    def test_normalization(self):
        readable, compact = normalize_text("بـی‌غیــرت")
        self.assertIn("بیغیرت", compact)


if __name__ == "__main__":
    unittest.main(verbosity=2)
