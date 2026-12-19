# -*- coding: utf-8 -*-
"""Persian-aware moderation rules for family-directed abuse only."""

import re
from typing import Optional

_ARABIC_TRANSLATION = str.maketrans({
    "ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه", "ھ": "ه",
    "ؤ": "و", "أ": "ا", "إ": "ا", "ٱ": "ا",
})
_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u06D6-\u06ED]")

# Only terms directly related to بی‌غیرتی / بی‌ناموسی are prohibited.
# Generic insults such as بی‌حیا، بی‌ادب، بی‌شخصیت، بی‌شرف, etc. are intentionally excluded.
_DIRECT_ABUSE = (
    "بیغیرت", "بیغیرتی", "بیغیرتیت", "بیغیرتا", "بیناموس", "بیناموسی",
    "غیرتنداری", "غیرتنیست", "غیرتندارین", "غیرتتنیست",
)
_FAMILY_COMPOUND_ABUSE = (
    "مادرجنده", "خواهرجنده", "مادرقحبه", "خواهرقحبه",
    "مادرکونی", "خواهرکونی", "motherfucker", "yourmom", "yoursister",
)

# Family references addressed to the other person. First-person references such
# as «مادرم» are intentionally not included.
_FAMILY_TARGETS = (
    "مادرت", "مامانت", "ننت", "خواهرت", "آبجیت", "آبجیتو", "مادرتو",
    "خواهرتو", "مامانتو", "ننتو", "مادرته", "خواهرته", "مامانته",
    "مادرش", "مامانش", "خواهرش", "آبجیش", "ننش", "پدرت", "بابات",
    "باباتو", "پدرتو", "باباته", "برادرت", "داداشت", "داداشتو",
    "برادرتو", "همسرت", "زنته", "زنتو", "عمت", "خالهات", "خالهتو",
    "دخترت", "پسرت", "خانوادت", "خانوادهات",
)
# Broader family words are used only when an explicitly sexual/abusive context
# is present, so ordinary mentions such as «مادرم مدرسه رفت» stay allowed.
_FAMILY_REFERENCES = (
    "مادر", "مامان", "ننه", "خواهر", "آبجی", "پدر", "بابا", "برادر",
    "داداش", "همسر", "زن", "عمه", "خاله", "دختر", "پسر", "خانواده",
)
_DISCUSSION_WORDS = (
    "بیا", "بیای", "راجب", "راجع", "درباره", "درمورد", "صحبت", "حرف",
    "بحث", "گپ", "بگو", "بگیم", "حرفبزن", "صحبتکن", "حرفبزنیم",
    "صحبتبکنیم", "راجعهبگو", "درموردبگو", "میخوام", "میخوای", "میخای",
    "میخواید", "میخواد", "میخوامش",
)
_SEXUAL_OR_FAMILY_ABUSE_WORDS = (
    "سکس", "سکسی", "جنسی", "رابطهجنسی", "زناشویی", "همبستر", "همخواب",
    "بخواب", "بخوابم", "جنده", "فاحشه", "قحبه", "کیر", "کص", "کون",
    "کونی", "کسکش", "کصکش", "گایید", "گاییدی", "گاییدن", "بکنمت",
    "بکنم", "بکن", "لمس", "دستبزن", "fuck", "sex",
)


def normalize_text(value: str) -> tuple[str, str]:
    """Return readable and compact forms, normalized for Persian/Arabic variants."""
    value = (value or "").translate(_ARABIC_TRANSLATION).lower()
    value = _DIACRITICS_RE.sub("", value).replace("ـ", "")
    value = re.sub(r"(.)\1+", r"\1", value, flags=re.DOTALL)
    readable = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    readable = re.sub(r"_+", " ", readable)
    readable = re.sub(r"\s+", " ", readable).strip()
    compact = re.sub(r"[^0-9a-z\u0600-\u06ff]+", "", value, flags=re.UNICODE)
    return readable, compact


def detect_prohibited(value: str) -> Optional[str]:
    """Flag family-directed abuse/sexual references; ordinary sexual media/text is allowed."""
    if not value:
        return None

    _readable, compact = normalize_text(value)

    if any(term in compact for term in _DIRECT_ABUSE):
        return "توهین درباره بی‌غیرتی/بی‌ناموسی"
    if any(term in compact for term in _FAMILY_COMPOUND_ABUSE):
        return "توهین جنسی درباره خانواده"

    has_family_target = any(term in compact for term in _FAMILY_TARGETS)
    has_family_reference = any(term in compact for term in _FAMILY_REFERENCES)
    if not has_family_reference:
        return None

    has_discussion_context = any(term in compact for term in _DISCUSSION_WORDS)
    has_sexual_or_abuse_context = any(term in compact for term in _SEXUAL_OR_FAMILY_ABUSE_WORDS)

    if has_sexual_or_abuse_context:
        return "محتوای جنسی یا توهین‌آمیز درباره خانواده"
    if has_family_target and has_discussion_context:
        return "بی‌احترامی و صحبت نامناسب درباره خانواده"
    return None


_LINK_RE = re.compile(
    r"(?i)(?:https?://|www\.|t\.me/|telegram\.me/|telegram\.dog/|tg://|joinchat/|"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:\b|/))"
)
_TELEGRAM_USERNAME_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{5,}")


def contains_link(value: str) -> bool:
    if not value:
        return False
    return bool(_LINK_RE.search(value) or _TELEGRAM_USERNAME_RE.search(value))
