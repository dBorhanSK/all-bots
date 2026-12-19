# -*- coding: utf-8 -*-
"""Telegram Group Guard — Flask webhook, memory-only state, no database."""

from __future__ import annotations

import hashlib
import hmac
import html
import io
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, request
import telebot
from telebot import types

from moderation import contains_link, detect_prohibited

# -----------------------------------------------------------------------------
# Base configuration (the gateway injects these from bots-config.json)
# -----------------------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
DEFAULT_WARN_LIMIT = max(1, min(20, int(os.getenv("WARN_LIMIT", "5"))))
OCR_ENABLED = os.getenv("OCR_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
OCR_MAX_FILE_MB = max(1, int(os.getenv("OCR_MAX_FILE_MB", "5")))
OCR_MAX_FRAMES = min(16, max(1, int(os.getenv("OCR_MAX_FRAMES", "8"))))
BIO_CACHE_TTL_SECONDS = max(0, int(os.getenv("BIO_CACHE_TTL_SECONDS", "5")))
WARNING_DELETE_SECONDS_DEFAULT = 30
MUTE_MINUTES_DEFAULT = 60

WEBHOOK_BASE_URL = (
    os.getenv("WEBHOOK_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
if not WEBHOOK_SECRET and BOT_TOKEN:
    WEBHOOK_SECRET = hashlib.sha256((BOT_TOKEN + ":telegram-group-guard").encode()).hexdigest()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("group-guard")

app = Flask(__name__)
bot: Optional[telebot.TeleBot] = telebot.TeleBot(BOT_TOKEN, threaded=True) if BOT_TOKEN else None

# All runtime data is intentionally in memory. It resets after process restart/deploy.
_warning_counts: dict[tuple[int, int], int] = defaultdict(int)
_warning_lock = threading.RLock()
_settings_lock = threading.RLock()
_default_group_settings = {
    "warn_limit": DEFAULT_WARN_LIMIT,
    "warning_delete_seconds": WARNING_DELETE_SECONDS_DEFAULT,
    "mute_minutes": MUTE_MINUTES_DEFAULT,
    "be_filter": True,
    "family_filter": True,
    "bio_link_check": True,
    "media_ocr": OCR_ENABLED,
    "delete_violations": True,
}
_group_settings: dict[int, dict] = {}
_custom_terms: dict[int, set[str]] = defaultdict(set)
_whitelisted_users: dict[int, set[int]] = defaultdict(set)

_user_bio_cache: dict[int, tuple[float, Optional[str]]] = {}
_user_bio_lock = threading.Lock()

# -----------------------------------------------------------------------------
# General helpers
# -----------------------------------------------------------------------------


def _get_user_name(user) -> str:
    name = " ".join(
        part for part in [getattr(user, "first_name", ""), getattr(user, "last_name", "")]
        if part
    )
    if not name:
        name = getattr(user, "username", None) or "کاربر"
    return html.escape(name)


def _user_mention(user) -> str:
    return f'<a href="tg://user?id={int(user.id)}">{_get_user_name(user)}</a>'


def _is_group_chat(chat) -> bool:
    return getattr(chat, "type", "") in {"group", "supergroup"}


def _is_group(message) -> bool:
    return _is_group_chat(getattr(message, "chat", None))


def _is_admin(chat_id: int, user_id: int) -> bool:
    if bot is None:
        return False
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"creator", "administrator"}
    except Exception as exc:
        logger.warning("Could not check admin status for %s in %s: %s", user_id, chat_id, exc)
        return False


def _get_settings(chat_id: int) -> dict:
    with _settings_lock:
        if int(chat_id) not in _group_settings:
            _group_settings[int(chat_id)] = _default_group_settings.copy()
        return _group_settings[int(chat_id)].copy()


def _set_group_setting(chat_id: int, key: str, value) -> None:
    with _settings_lock:
        if int(chat_id) not in _group_settings:
            _group_settings[int(chat_id)] = _default_group_settings.copy()
        _group_settings[int(chat_id)][key] = value


def _get_custom_terms(chat_id: int) -> set[str]:
    with _settings_lock:
        return set(_custom_terms.get(int(chat_id), set()))


def _get_user_bio(user_id: int) -> Optional[str]:
    """Best-effort getChat bio lookup; Telegram does not guarantee every member's bio."""
    if bot is None:
        return None

    now = time.monotonic()
    user_id = int(user_id)
    if BIO_CACHE_TTL_SECONDS > 0:
        with _user_bio_lock:
            cached = _user_bio_cache.get(user_id)
            if cached and now - cached[0] < BIO_CACHE_TTL_SECONDS:
                return cached[1]

    bio: Optional[str]
    try:
        user_chat = bot.get_chat(user_id)
        raw_bio = getattr(user_chat, "bio", None)
        bio = str(raw_bio) if raw_bio is not None else None
    except Exception as exc:
        logger.debug("Bio unavailable for user %s: %s", user_id, exc)
        bio = None

    if BIO_CACHE_TTL_SECONDS > 0:
        with _user_bio_lock:
            _user_bio_cache[user_id] = (now, bio)
            if len(_user_bio_cache) > 5000:
                cutoff = now - BIO_CACHE_TTL_SECONDS
                expired = [uid for uid, (stamp, _value) in _user_bio_cache.items() if stamp < cutoff]
                for uid in expired:
                    _user_bio_cache.pop(uid, None)
                if len(_user_bio_cache) > 5000:
                    for uid in list(_user_bio_cache)[:1000]:
                        _user_bio_cache.pop(uid, None)
    return bio


def _warning_count(chat_id: int, user_id: int) -> int:
    with _warning_lock:
        return int(_warning_counts[(int(chat_id), int(user_id))])


def _increment_warning(chat_id: int, user_id: int, limit: int) -> int:
    key = (int(chat_id), int(user_id))
    with _warning_lock:
        _warning_counts[key] = min(int(limit), _warning_counts[key] + 1)
        return int(_warning_counts[key])


def _reset_warning(chat_id: int, user_id: int) -> None:
    with _warning_lock:
        _warning_counts[(int(chat_id), int(user_id))] = 0


def _delete_message_ids(chat_id: int, message_id: int) -> None:
    if bot is None:
        return
    try:
        bot.delete_message(int(chat_id), int(message_id))
    except Exception as exc:
        logger.debug("Could not delete message %s in %s: %s", message_id, chat_id, exc)


def _schedule_delete(chat_id: int, message_id: int, delay_seconds: int) -> None:
    if delay_seconds <= 0:
        return
    timer = threading.Timer(
        int(delay_seconds), _delete_message_ids,
        args=(int(chat_id), int(message_id)),
    )
    timer.daemon = True
    timer.start()


def _delete_original_message(message, delay_seconds: int = 0) -> None:
    if message is None:
        return
    if delay_seconds > 0:
        _schedule_delete(message.chat.id, message.message_id, delay_seconds)
    else:
        _delete_message_ids(message.chat.id, message.message_id)


def _mute_duration_label(minutes: int) -> str:
    minutes = int(minutes)
    if minutes <= 0:
        return "نامحدود"
    if minutes < 60:
        return f"{minutes} دقیقه"
    if minutes % 1440 == 0:
        return f"{minutes // 1440} روز"
    if minutes % 60 == 0:
        return f"{minutes // 60} ساعت"
    return f"{minutes} دقیقه"


def _apply_mute(chat_id: int, user_id: int, minutes: int) -> tuple[bool, str]:
    """Mute a member. Requires the bot to be an admin with Restrict Members."""
    if bot is None:
        return False, "ربات راه‌اندازی نشده است"
    try:
        permissions = types.ChatPermissions(
            can_send_messages=False,
            can_send_audios=False,
            can_send_documents=False,
            can_send_photos=False,
            can_send_videos=False,
            can_send_video_notes=False,
            can_send_voice_notes=False,
            can_send_polls=False,
            can_send_other_messages=False,
            can_add_web_page_previews=False,
        )
        until_date = None if int(minutes) <= 0 else int(time.time()) + int(minutes) * 60
        result = bot.restrict_chat_member(
            chat_id=int(chat_id),
            user_id=int(user_id),
            permissions=permissions,
            until_date=until_date,
            use_independent_chat_permissions=True,
        )
        if result is False:
            return False, "تلگرام محدودیت را نپذیرفت"
        return True, _mute_duration_label(minutes)
    except Exception as exc:
        logger.warning("Could not mute user %s in %s: %s", user_id, chat_id, exc)
        return False, str(exc)


def _unmute_user(chat_id: int, user_id: int) -> tuple[bool, str]:
    if bot is None:
        return False, "ربات راه‌اندازی نشده است"
    try:
        permissions = types.ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
        )
        result = bot.restrict_chat_member(
            chat_id=int(chat_id), user_id=int(user_id),
            permissions=permissions, use_independent_chat_permissions=True,
        )
        return (result is not False), "رفع سکوت" if result is not False else "تلگرام درخواست را نپذیرفت"
    except Exception as exc:
        logger.warning("Could not unmute user %s in %s: %s", user_id, chat_id, exc)
        return False, str(exc)


def _send_ephemeral_notice(
    chat_id: int,
    text: str,
    *,
    reply_to_message_id: Optional[int] = None,
    delete_after: Optional[int] = None,
):
    if bot is None:
        return None
    try:
        sent = bot.send_message(
            int(chat_id), text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_to_message_id=reply_to_message_id,
            allow_sending_without_reply=True,
        )
        delay = WARNING_DELETE_SECONDS_DEFAULT if delete_after is None else int(delete_after)
        if delay > 0:
            _schedule_delete(sent.chat.id, sent.message_id, delay)
        return sent
    except Exception as exc:
        logger.warning("Could not send moderation notice to %s: %s", chat_id, exc)
        return None

# -----------------------------------------------------------------------------
# Warning and fifth-warning action
# -----------------------------------------------------------------------------


def _warning_text(user, reason: str, count: int, limit: int, muted: bool = False, mute_label: str = "") -> str:
    mention = _user_mention(user)
    user_id = int(user.id)
    if muted:
        return (
            "🚫 <b>سکوت اعمال شد</b>\n"
            f"👤 {mention}  <code>{user_id}</code>\n"
            f"⚠️ اخطار: <b>{count}/{limit}</b>\n"
            f"🔇 مدت سکوت: <b>{html.escape(mute_label)}</b>"
        )

    reason_line = "🔗 لینک در بیو" if reason == "وجود لینک در بیو" else f"📌 {html.escape(reason)}"
    if reason == "وجود لینک در بیو":
        instruction = "بیوت رو بردار و بعد پیام بده؛ وگرنه سکوت می‌شی."
    else:
        instruction = "این نوع توهین درباره بی/خانواده ممنوعه؛ تکرار کنی سکوت می‌شی."
    return (
        f"⚠️ <b>اخطار {count}/{limit}</b>\n"
        f"👤 {mention}  <code>{user_id}</code>\n"
        f"{reason_line}\n"
        f"{instruction}"
    )


def _send_silence_reply(message, delete_after: int) -> bool:
    """Send the exact command expected by Digi Bot as a reply to the offender."""
    if bot is None or message is None:
        return False
    try:
        sent = bot.send_message(
            message.chat.id,
            "سکوت",
            reply_to_message_id=message.message_id,
            allow_sending_without_reply=False,
        )
        if delete_after > 0:
            _schedule_delete(sent.chat.id, sent.message_id, delete_after)
        return True
    except Exception as exc:
        logger.warning("Could not send the Digi Bot silence reply: %s", exc)
        return False


def register_violation(
    *,
    chat_id: int,
    user,
    reason: str,
    message=None,
    private_chat_id: Optional[int] = None,
    member_is_present: bool = True,
    reject_join_request: bool = False,
) -> int:
    settings = _get_settings(chat_id)
    limit = int(settings["warn_limit"])
    count = _increment_warning(chat_id, int(user.id), limit)
    delete_after = int(settings["warning_delete_seconds"])

    # On warning 1..limit-1, remove the offending message immediately (when
    # enabled). On the threshold warning, first send the Digi Bot reply and
    # apply the mute; then remove the offending message after a short grace.
    if message is not None and settings["delete_violations"] and count < limit:
        _delete_original_message(message)

    muted = False
    mute_label = ""
    if member_is_present and message is not None and count >= limit:
        _send_silence_reply(message, delete_after)
        muted, mute_label = _apply_mute(chat_id, int(user.id), int(settings["mute_minutes"]))
        if settings["delete_violations"]:
            # Briefly leave the replied-to message available to Digi Bot; then clean it.
            _delete_original_message(message, delay_seconds=3)

    if private_chat_id is not None:
        if count >= limit:
            text = (
                f"🚫 <b>اخطار {count}/{limit}</b>\n"
                "لینک داخل بیوت باعث رد درخواست عضویت شد. لینک را پاک کن و دوباره درخواست بده."
            )
        else:
            text = (
                f"⚠️ <b>اخطار {count}/{limit}</b>\n"
                "لینک داخل بیوت هست؛ لینک را پاک کن و دوباره درخواست عضویت بده."
            )
        sent = _send_ephemeral_notice(
            private_chat_id, text, delete_after=delete_after
        )
        if reject_join_request or count >= limit:
            try:
                if bot is not None:
                    bot.decline_chat_join_request(int(chat_id), int(user.id))
            except Exception as exc:
                logger.warning("Could not decline join request for %s: %s", user.id, exc)
        return count

    if count >= limit:
        if muted:
            text = _warning_text(user, reason, count, limit, muted=True, mute_label=mute_label)
        else:
            text = (
                "🚨 <b>اخطار ۵/۵</b>\n"
                f"👤 {_user_mention(user)}  <code>{int(user.id)}</code>\n"
                "⚠️ اقدام سکوت ناموفق بود؛ دسترسی Restrict Members ربات را بررسی کنید."
            )
    else:
        text = _warning_text(user, reason, count, limit)

    _send_ephemeral_notice(
        chat_id, text,
        reply_to_message_id=getattr(message, "message_id", None),
        delete_after=delete_after,
    )
    return count

# -----------------------------------------------------------------------------
# GIF / sticker OCR
# -----------------------------------------------------------------------------


def _get_animation_file_id(message) -> Optional[str]:
    content_type = getattr(message, "content_type", "")
    if content_type == "animation" and getattr(message, "animation", None):
        return message.animation.file_id
    if content_type == "document" and getattr(message, "document", None):
        doc = message.document
        mime = (getattr(doc, "mime_type", "") or "").lower()
        file_name = (getattr(doc, "file_name", "") or "").lower()
        if mime in {"image/gif", "application/x-tgsticker", "video/webm"} or file_name.endswith(
            (".gif", ".tgs", ".webm")
        ):
            return doc.file_id
    if content_type == "sticker" and getattr(message, "sticker", None):
        return message.sticker.file_id
    return None


def _ocr_pillow_image(image, pytesseract) -> str:
    """Preprocess small Telegram sticker frames for more readable OCR."""
    from PIL import ImageOps, ImageFilter

    try:
        gray = ImageOps.grayscale(image.convert("RGB"))
        gray = ImageOps.autocontrast(gray)
        width, height = gray.size
        scale = 2 if max(width, height) < 700 else 1
        if scale > 1:
            gray = gray.resize((width * scale, height * scale))
        gray = gray.filter(ImageFilter.SHARPEN)
        text = pytesseract.image_to_string(
            gray, lang="fas+eng", config="--oem 1 --psm 6", timeout=4
        )
        if not text or not text.strip():
            text = pytesseract.image_to_string(
                gray, lang="fas+eng", config="--oem 1 --psm 11", timeout=4
            )
        return (text or "").strip()
    except Exception as exc:
        logger.debug("OCR image preprocessing failed: %s", exc)
        return ""


def extract_animation_text(message, max_frames: Optional[int] = None) -> str:
    """Read visible text from GIF, static WebP, TGS and WebM sticker frames.

    OCR only reads text visible in sampled frames. It does not understand a
    purely visual/sexual image or infer context from artwork without text.
    """
    if bot is None:
        return ""
    file_id = _get_animation_file_id(message)
    if not file_id:
        return ""

    frame_limit = min(16, max(1, int(max_frames or OCR_MAX_FRAMES)))
    max_bytes = OCR_MAX_FILE_MB * 1024 * 1024
    try:
        file_info = bot.get_file(file_id)
        file_size = int(getattr(file_info, "file_size", 0) or 0)
        if file_size and file_size > max_bytes:
            logger.info("Skipping OCR: media exceeds %s MB", OCR_MAX_FILE_MB)
            return ""
        media_bytes = bot.download_file(file_info.file_path)
        if not media_bytes or len(media_bytes) > max_bytes:
            return ""

        import pytesseract
        from PIL import Image

        recognized: list[str] = []
        remote_suffix = Path(file_info.file_path).suffix.lower()

        # Telegram animated vector sticker (TGS): render representative Lottie frames.
        if remote_suffix == ".tgs":
            from rlottie_python import LottieAnimation

            with tempfile.TemporaryDirectory(prefix="guard_tgs_") as temp_dir:
                tgs_path = Path(temp_dir) / "sticker.tgs"
                tgs_path.write_bytes(media_bytes)
                with LottieAnimation.from_tgs(path=str(tgs_path)) as animation:
                    total_frames = max(1, int(animation.lottie_animation_get_totalframe()))
                    sample_count = min(frame_limit, total_frames)
                    frame_numbers = (
                        [0] if sample_count <= 1 else sorted({
                            round(index * (total_frames - 1) / (sample_count - 1))
                            for index in range(sample_count)
                        })
                    )
                    for frame_number in frame_numbers:
                        try:
                            frame = animation.render_pillow_frame(frame_num=frame_number)
                            text = _ocr_pillow_image(frame, pytesseract)
                            if text:
                                recognized.append(text)
                        except Exception as exc:
                            logger.debug("TGS OCR frame %s skipped: %s", frame_number, exc)
            return "\n".join(recognized)

        # Static Telegram stickers (WebP).
        if remote_suffix == ".webp":
            with Image.open(io.BytesIO(media_bytes)) as sticker_image:
                return _ocr_pillow_image(sticker_image, pytesseract)

        # GIF animations and Telegram video stickers (WebM).
        with tempfile.TemporaryDirectory(prefix="guard_media_ocr_") as temp_dir:
            temp_path = Path(temp_dir)
            suffix = remote_suffix if remote_suffix in {".gif", ".mp4", ".webm"} else ".mp4"
            input_path = temp_path / f"source{suffix}"
            input_path.write_bytes(media_bytes)
            output_pattern = str(temp_path / "frame_%02d.png")

            duration = 0.0
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(input_path)],
                    capture_output=True, text=True, timeout=6, check=False,
                )
                if probe.returncode == 0:
                    duration = float((probe.stdout or "").strip() or 0)
            except Exception:
                duration = 0.0

            fps = min(10.0, max(0.5, frame_limit / max(duration, 0.25))) if duration else 1.0
            command = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
                "-i", str(input_path), "-vf", f"fps={fps:.6f},scale=1000:-2",
                "-frames:v", str(frame_limit), output_pattern,
            ]
            result = subprocess.run(command, capture_output=True, timeout=30, check=False)
            if result.returncode != 0:
                logger.info("ffmpeg could not decode media: %s", result.stderr[-250:].decode("utf-8", "ignore"))
                return ""

            for frame_path in sorted(temp_path.glob("frame_*.png"))[:frame_limit]:
                try:
                    with Image.open(frame_path) as frame:
                        text = _ocr_pillow_image(frame, pytesseract)
                    if text:
                        recognized.append(text)
                except Exception as exc:
                    logger.debug("Animation OCR frame skipped: %s", exc)

        return "\n".join(recognized)
    except FileNotFoundError as exc:
        logger.warning("OCR dependency missing (ffmpeg/Tesseract): %s", exc)
    except Exception as exc:
        logger.warning("Animation OCR failed: %s", exc)
    return ""

# -----------------------------------------------------------------------------
# Moderation pipeline
# -----------------------------------------------------------------------------


def moderate_message(message) -> None:
    if bot is None or not _is_group(message):
        return

    user = getattr(message, "from_user", None)
    if user is None or getattr(user, "is_bot", False):
        return

    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    # Commands are handled separately and should not produce moderation warnings.
    if text.strip().startswith("/"):
        return

    if _is_admin(message.chat.id, user.id):
        return

    with _settings_lock:
        allowed = int(user.id) in _whitelisted_users.get(int(message.chat.id), set())
    if allowed:
        return

    settings = _get_settings(message.chat.id)

    # Best-effort bio scan on each member message. Telegram may omit the bio.
    if settings["bio_link_check"]:
        user_bio = _get_user_bio(int(user.id))
        if user_bio and contains_link(user_bio):
            register_violation(
                chat_id=message.chat.id,
                user=user,
                reason="وجود لینک در بیو",
                message=message,
                member_is_present=True,
            )
            return

    reason = detect_prohibited(
        text,
        enable_be_filter=bool(settings["be_filter"]),
        enable_family_filter=bool(settings["family_filter"]),
        extra_terms=_get_custom_terms(message.chat.id),
    )

    if reason is None and settings["media_ocr"]:
        content_type = getattr(message, "content_type", "")
        if content_type in {"animation", "document", "sticker"} and _get_animation_file_id(message):
            image_text = extract_animation_text(message)
            reason = detect_prohibited(
                image_text,
                enable_be_filter=bool(settings["be_filter"]),
                enable_family_filter=bool(settings["family_filter"]),
                extra_terms=_get_custom_terms(message.chat.id),
            )
            if reason:
                reason = f"نوشته نامناسب داخل GIF/استیکر: {reason}"

    if reason:
        register_violation(
            chat_id=message.chat.id,
            user=user,
            reason=reason,
            message=message,
            member_is_present=True,
        )

# -----------------------------------------------------------------------------
# Admin panel
# -----------------------------------------------------------------------------


def _setting_label(settings: dict, key: str, title: str) -> str:
    return f"{title}: {'✅ روشن' if settings[key] else '❌ خاموش'}"


def _panel_text(chat_id: int) -> str:
    s = _get_settings(chat_id)
    mute_label = _mute_duration_label(s["mute_minutes"])
    return (
        "🛡️ <b>پنل مدیریت گارد</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ حد اخطار: <b>{s['warn_limit']}</b>\n"
        f"🧹 حذف پیام اخطار: <b>{s['warning_delete_seconds']} ثانیه</b>\n"
        f"🔇 سکوت بعد از اخطار آخر: <b>{html.escape(mute_label)}</b>\n\n"
        f"{_setting_label(s, 'be_filter', 'فیلتر بی‌غیرتی/بی‌ناموسی')}\n"
        f"{_setting_label(s, 'family_filter', 'فیلتر توهین و محتوای جنسی خانوادگی')}\n"
        f"{_setting_label(s, 'bio_link_check', 'بررسی لینک بیو (در صورت دسترسی تلگرام)')}\n"
        f"{_setting_label(s, 'media_ocr', 'OCR نوشته GIF و استیکر')}\n"
        f"{_setting_label(s, 'delete_violations', 'حذف پیام متخلف')}\n\n"
        f"🧩 عبارت‌های سفارشی: <b>{len(_get_custom_terms(chat_id))}</b>\n"
        f"👥 کاربران مستثنا: <b>{len(_whitelisted_users.get(int(chat_id), set()))}</b>\n\n"
        "<i>تغییرات پنل و اخطارها فقط در حافظه‌اند و با ری‌استارت پاک می‌شوند.</i>"
    )


def _panel_markup(chat_id: int):
    s = _get_settings(chat_id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(
            _setting_label(s, "be_filter", "بی‌غیرتی/بی‌ناموسی"),
            callback_data="gg:toggle:be_filter",
        ),
        types.InlineKeyboardButton(
            _setting_label(s, "family_filter", "توهین خانوادگی"),
            callback_data="gg:toggle:family_filter",
        ),
    )
    markup.add(
        types.InlineKeyboardButton(
            _setting_label(s, "bio_link_check", "لینک بیو"),
            callback_data="gg:toggle:bio_link_check",
        ),
        types.InlineKeyboardButton(
            _setting_label(s, "media_ocr", "OCR رسانه"),
            callback_data="gg:toggle:media_ocr",
        ),
    )
    markup.add(types.InlineKeyboardButton(
        _setting_label(s, "delete_violations", "حذف پیام متخلف"),
        callback_data="gg:toggle:delete_violations",
    ))
    markup.add(
        types.InlineKeyboardButton(f"⚠️ تعداد اخطار: {s['warn_limit']}  ↻", callback_data="gg:cycle:warn_limit"),
        types.InlineKeyboardButton(f"🧹 حذف اخطار: {s['warning_delete_seconds']}ث  ↻", callback_data="gg:cycle:warning_delete_seconds"),
    )
    markup.add(types.InlineKeyboardButton(
        f"🔇 مدت سکوت: {_mute_duration_label(s['mute_minutes'])}  ↻",
        callback_data="gg:cycle:mute_minutes",
    ))
    markup.add(
        types.InlineKeyboardButton("🧩 مدیریت کلمات", callback_data="gg:terms"),
        types.InlineKeyboardButton("👥 استثنای کاربران", callback_data="gg:allowlist"),
    )
    markup.add(
        types.InlineKeyboardButton("🔄 تازه‌سازی", callback_data="gg:refresh"),
        types.InlineKeyboardButton("✖ بستن پنل", callback_data="gg:close"),
    )
    return markup


def _require_admin_message(message) -> bool:
    if not _is_group(message):
        bot.reply_to(message, "این دستور را داخل گروه اجرا کنید.")
        return False
    if not _is_admin(message.chat.id, message.from_user.id):
        bot.reply_to(message, "⛔ فقط مدیران گروه اجازه استفاده از پنل را دارند.")
        return False
    return True


def _send_panel(message) -> None:
    if not _require_admin_message(message):
        return
    bot.send_message(
        message.chat.id,
        _panel_text(message.chat.id),
        parse_mode="HTML",
        reply_markup=_panel_markup(message.chat.id),
        disable_web_page_preview=True,
    )


def _send_terms_help(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "🧩 <b>مدیریت عبارت‌های ممنوعه</b>\n"
        "برای افزودن عبارت:\n<code>/addword عبارت</code>\n\n"
        "برای حذف عبارت:\n<code>/delword عبارت</code>\n\n"
        "نمایش عبارت‌ها: <code>/words</code>\n"
        "پاک‌کردن همه: <code>/clearwords</code>\n\n"
        "عبارت سفارشی فقط در همین گروه اعمال می‌شود و با ری‌استارت پاک می‌شود.\n"
        "نکته: افزودن کلمهٔ تنها «بی» ممنوع است، چون در فارسی کاربرد عادی زیادی دارد.",
        parse_mode="HTML",
    )


def _send_allowlist_help(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "👥 <b>استثنای کاربران</b>\n"
        "برای مستثناکردن یک عضو، روی پیام او ریپلای کن و بفرست:\n"
        "<code>/allowuser</code>\n\n"
        "برای حذف از استثنا:\n<code>/unallowuser</code>\n\n"
        "کاربران مستثناشده از فیلتر خودکار این گروه عبور می‌کنند.",
        parse_mode="HTML",
    )


if bot is not None:

    @bot.message_handler(commands=["start", "help", "rules"])
    def command_help(message):
        text = (
            "🛡️ <b>گارد مدیریت گروه</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "• فیلتر بی‌غیرتی/بی‌ناموسی و توهین یا صحبت جنسی درباره خانواده.\n"
            "• محتوای جنسی بدون توهین خانوادگی به‌تنهایی تخلف نیست.\n"
            "• نوشتهٔ قابل‌خواندن در GIF، استیکر ثابت، TGS و WebM بررسی می‌شود؛ تصویر بدون نوشته قابل فهم معنایی نیست.\n"
            "• لینک بیو فقط وقتی تشخیص داده می‌شود که تلگرام اطلاعات بیو را در اختیار ربات بگذارد.\n"
            "• در اخطار پنجم، ربات «سکوت» را ریپلای می‌کند و خودش هم عضو را محدود می‌کند.\n\n"
            "<b>دستورات اعضا</b>\n"
            "<code>/warns</code> — تعداد اخطارهای شما\n"
            "<code>/status</code> — وضعیت ربات\n\n"
            "<b>دستورات مدیران</b>\n"
            "<code>/panel</code> — پنل تنظیمات\n"
            "<code>/resetwarn</code> — پاک‌کردن اخطار (با ریپلای)\n"
            "<code>/unmute</code> — رفع سکوت (با ریپلای)\n"
            "<code>/addword</code> و <code>/delword</code> — مدیریت عبارت‌ها\n"
            "<code>/allowuser</code> و <code>/unallowuser</code> — مدیریت استثناها"
        )
        bot.send_message(message.chat.id, text, parse_mode="HTML", disable_web_page_preview=True)

    @bot.message_handler(commands=["panel", "guardpanel", "settings"])
    def command_panel(message):
        _send_panel(message)

    @bot.message_handler(commands=["warns"])
    def command_warns(message):
        if not _is_group(message):
            bot.reply_to(message, "این دستور را داخل گروه اجرا کنید.")
            return
        s = _get_settings(message.chat.id)
        count = _warning_count(message.chat.id, message.from_user.id)
        bot.reply_to(
            message,
            f"📊 اخطارهای شما: <b>{count}/{s['warn_limit']}</b>",
            parse_mode="HTML",
        )

    @bot.message_handler(commands=["status"])
    def command_status(message):
        s = _get_settings(message.chat.id) if _is_group(message) else _default_group_settings
        status_text = (
            "🛡️ <b>وضعیت گارد</b>\n"
            f"اخطار: <b>{s['warn_limit']}</b>\n"
            f"حذف پیام اخطار: <b>{s['warning_delete_seconds']} ثانیه</b>\n"
            f"مدت سکوت: <b>{html.escape(_mute_duration_label(s['mute_minutes']))}</b>\n"
            f"OCR رسانه: <b>{'فعال' if s['media_ocr'] else 'غیرفعال'}</b>\n"
            "ذخیره‌سازی: <b>فقط حافظه؛ بدون دیتابیس</b>"
        )
        bot.send_message(message.chat.id, status_text, parse_mode="HTML")

    @bot.message_handler(commands=["resetwarn"])
    def command_reset_warn(message):
        if not _require_admin_message(message):
            return
        target = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        if target is None:
            bot.reply_to(message, "برای پاک‌کردن اخطار، این دستور را با ریپلای روی پیام کاربر بفرست.")
            return
        _reset_warning(message.chat.id, int(target.id))
        bot.reply_to(message, f"✅ اخطارهای {_user_mention(target)} پاک شد.", parse_mode="HTML")

    @bot.message_handler(commands=["unmute"])
    def command_unmute(message):
        if not _require_admin_message(message):
            return
        target = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        if target is None:
            bot.reply_to(message, "برای رفع سکوت، این دستور را با ریپلای روی پیام کاربر بفرست.")
            return
        ok, detail = _unmute_user(message.chat.id, int(target.id))
        bot.reply_to(
            message,
            ("✅ سکوت کاربر برداشته شد." if ok else f"❌ رفع سکوت انجام نشد: {html.escape(detail)}"),
            parse_mode="HTML",
        )

    @bot.message_handler(commands=["addword", "delword"])
    def command_manage_word(message):
        if not _require_admin_message(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            bot.reply_to(message, "عبارت را هم بنویس. مثال: <code>/addword بی‌غیرت</code>", parse_mode="HTML")
            return
        term = parts[1].strip()
        from moderation import normalize_text
        _readable, compact = normalize_text(term)
        if len(compact) < 3 or compact == "بی":
            bot.reply_to(message, "⛔ این عبارت بیش از حد کوتاه یا عمومی است و اضافه نمی‌شود.")
            return
        with _settings_lock:
            terms = _custom_terms[int(message.chat.id)]
            if message.text.split(maxsplit=1)[0].split("@")[0] == "/addword":
                terms.add(compact)
                response = f"✅ عبارت <code>{html.escape(term)}</code> به فیلتر همین گروه اضافه شد."
            else:
                if compact in terms:
                    terms.remove(compact)
                    response = f"✅ عبارت <code>{html.escape(term)}</code> حذف شد."
                else:
                    response = "این عبارت در فهرست سفارشی نبود."
        bot.reply_to(message, response, parse_mode="HTML")

    @bot.message_handler(commands=["words"])
    def command_words(message):
        if not _require_admin_message(message):
            return
        terms = sorted(_get_custom_terms(message.chat.id))
        text = "🧩 <b>عبارت‌های سفارشی</b>\n" + ("\n".join(f"• <code>{html.escape(x)}</code>" for x in terms) if terms else "هنوز عبارتی اضافه نشده است.")
        bot.reply_to(message, text, parse_mode="HTML")

    @bot.message_handler(commands=["clearwords"])
    def command_clear_words(message):
        if not _require_admin_message(message):
            return
        with _settings_lock:
            _custom_terms[int(message.chat.id)].clear()
        bot.reply_to(message, "✅ همه عبارت‌های سفارشی این گروه پاک شدند.")

    @bot.message_handler(commands=["allowuser", "unallowuser"])
    def command_allow_user(message):
        if not _require_admin_message(message):
            return
        target = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        if target is None:
            bot.reply_to(message, "این دستور را با ریپلای روی پیام کاربر بفرست.")
            return
        command = (message.text or "").split()[0].split("@")[0]
        with _settings_lock:
            users = _whitelisted_users[int(message.chat.id)]
            if command == "/allowuser":
                users.add(int(target.id))
                response = f"✅ {_user_mention(target)} از فیلتر خودکار مستثنا شد."
            else:
                users.discard(int(target.id))
                response = f"✅ {_user_mention(target)} از فهرست استثنا حذف شد."
        bot.reply_to(message, response, parse_mode="HTML")

    @bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("gg:")))
    def panel_callback(call):
        if call.message is None:
            bot.answer_callback_query(call.id)
            return
        chat_id = int(call.message.chat.id)
        if not _is_admin(chat_id, int(call.from_user.id)):
            bot.answer_callback_query(call.id, "فقط مدیران گروه اجازه تغییر تنظیمات را دارند.", show_alert=True)
            return

        parts = call.data.split(":")
        action = parts[1] if len(parts) > 1 else "refresh"
        key = parts[2] if len(parts) > 2 else ""

        if action == "toggle" and key in _default_group_settings:
            current = _get_settings(chat_id)[key]
            _set_group_setting(chat_id, key, not bool(current))
        elif action == "cycle" and key == "warn_limit":
            choices = [3, 5, 7, 10]
            current = _get_settings(chat_id)[key]
            _set_group_setting(chat_id, key, choices[(choices.index(current) + 1) % len(choices)] if current in choices else 5)
        elif action == "cycle" and key == "warning_delete_seconds":
            choices = [10, 30, 60]
            current = _get_settings(chat_id)[key]
            _set_group_setting(chat_id, key, choices[(choices.index(current) + 1) % len(choices)] if current in choices else 30)
        elif action == "cycle" and key == "mute_minutes":
            choices = [10, 30, 60, 360, 1440, 0]
            current = _get_settings(chat_id)[key]
            _set_group_setting(chat_id, key, choices[(choices.index(current) + 1) % len(choices)] if current in choices else 60)
        elif action == "terms":
            _send_terms_help(chat_id)
        elif action == "allowlist":
            _send_allowlist_help(chat_id)
        elif action == "close":
            try:
                bot.delete_message(chat_id, call.message.message_id)
            except Exception:
                pass
            bot.answer_callback_query(call.id, "پنل بسته شد.")
            return

        try:
            bot.edit_message_text(
                _panel_text(chat_id),
                chat_id=chat_id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=_panel_markup(chat_id),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.debug("Could not refresh panel message: %s", exc)
        bot.answer_callback_query(call.id, "تنظیمات به‌روزرسانی شد.")

    @bot.message_handler(content_types=[
        "text", "animation", "document", "sticker", "photo", "video", "video_note"
    ])
    def handle_group_message(message):
        moderate_message(message)

    @bot.edited_message_handler(content_types=[
        "text", "animation", "document", "sticker", "photo", "video", "video_note"
    ])
    def handle_edited_group_message(message):
        moderate_message(message)

    @bot.chat_join_request_handler()
    def handle_join_request(join_request):
        """Use Telegram's join-request bio field when available."""
        user = join_request.from_user
        chat_id = int(join_request.chat.id)
        settings = _get_settings(chat_id)
        bio = getattr(join_request, "bio", None) or ""
        if settings["bio_link_check"] and contains_link(bio):
            register_violation(
                chat_id=chat_id,
                user=user,
                reason="وجود لینک در بیو",
                private_chat_id=join_request.user_chat_id,
                member_is_present=False,
                reject_join_request=True,
            )
            return
        try:
            bot.approve_chat_join_request(chat_id, int(user.id))
        except Exception as exc:
            logger.warning("Could not approve clean join request for %s: %s", user.id, exc)

# -----------------------------------------------------------------------------
# Inline panel and API endpoints
# -----------------------------------------------------------------------------


@app.get("/")
def home():
    return jsonify({"service": "Telegram Group Guard", "status": "online"})


@app.get("/health")
def health():
    return jsonify({"status": "ok", "bot_configured": bot is not None})


@app.get("/settings")
def settings_info():
    return jsonify({
        "status": "ok",
        "default_warning_limit": DEFAULT_WARN_LIMIT,
        "warning_notice_delete_seconds": WARNING_DELETE_SECONDS_DEFAULT,
        "default_mute_minutes": MUTE_MINUTES_DEFAULT,
        "storage": "memory_only_no_database",
        "ai_model": False,
        "note": "Group-specific settings are available through /panel inside the group.",
    })


@app.post("/webhook/<path_secret>")
def telegram_webhook(path_secret: str):
    if bot is None:
        return jsonify({"error": "BOT_TOKEN is not configured"}), 503
    if not WEBHOOK_SECRET or not hmac.compare_digest(path_secret, WEBHOOK_SECRET):
        return jsonify({"error": "not found"}), 404
    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(header_secret, WEBHOOK_SECRET):
        return jsonify({"error": "unauthorized"}), 403
    update_data = request.get_json(silent=True)
    if not isinstance(update_data, dict):
        return jsonify({"error": "invalid update"}), 400
    try:
        update = types.Update.de_json(update_data)
        bot.process_new_updates([update])
    except Exception:
        logger.exception("Could not process Telegram update")
    return jsonify({"ok": True})


def configure_webhook() -> None:
    if bot is None:
        logger.error("BOT_TOKEN is missing. Add it to the guard section in bots-config.json.")
        return
    if not WEBHOOK_BASE_URL:
        logger.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL is missing; webhook was not configured.")
        return
    if not WEBHOOK_SECRET:
        logger.error("WEBHOOK_SECRET could not be created; webhook was not configured.")
        return

    webhook_url = f"{WEBHOOK_BASE_URL}/webhook/{WEBHOOK_SECRET}"
    try:
        bot.remove_webhook()
        time.sleep(0.5)
        result = bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=["message", "edited_message", "callback_query", "chat_join_request"],
            drop_pending_updates=False,
        )
        logger.info("Guard webhook configured: %s", result)
    except Exception as exc:
        logger.exception("Guard webhook setup failed: %s", exc)


configure_webhook()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
