# -*- coding: utf-8 -*-
"""Telegram Group Guard — Flask webhook, no database; warning counts stay in memory."""

from __future__ import annotations

import hashlib
import io
import hmac
import html
import logging
import os
import re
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
# Configuration
# -----------------------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
WARN_LIMIT = max(1, int(os.getenv("WARN_LIMIT", "5")))
OCR_ENABLED = os.getenv("OCR_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
OCR_MAX_FILE_MB = max(1, int(os.getenv("OCR_MAX_FILE_MB", "5")))
OCR_MAX_FRAMES = min(8, max(1, int(os.getenv("OCR_MAX_FRAMES", "8"))))
# Cache each user's bio briefly to avoid one getChat API call for every single message.
BIO_CACHE_TTL_SECONDS = max(0, int(os.getenv("BIO_CACHE_TTL_SECONDS", "5")))

WEBHOOK_BASE_URL = (
    os.getenv("WEBHOOK_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")

# Stable across Gunicorn workers; can be overridden with WEBHOOK_SECRET.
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

# Warning counts exist only in this process memory. They reset when Render
# restarts or deploys the service. No database or external storage is used.
_warning_counts: dict[tuple[int, int], int] = defaultdict(int)
_warning_lock = threading.Lock()

# Telegram may return a user's bio from getChat(user_id) in supported cases.
# None means the field could not be retrieved; an empty string means no bio.
_user_bio_cache: dict[int, tuple[float, Optional[str]]] = {}
_user_bio_lock = threading.Lock()

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------


def _get_user_name(user) -> str:
    name = " ".join(part for part in [getattr(user, "first_name", ""), getattr(user, "last_name", "")] if part)
    if not name:
        name = getattr(user, "username", None) or "کاربر"
    return html.escape(name)


def _is_group(message) -> bool:
    return getattr(getattr(message, "chat", None), "type", "") in {"group", "supergroup"}


def _is_admin(chat_id: int, user_id: int) -> bool:
    if bot is None:
        return False
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"creator", "administrator"}
    except Exception as exc:
        logger.warning("Could not check admin status for %s in %s: %s", user_id, chat_id, exc)
        return False


def _get_user_bio(user_id: int) -> Optional[str]:
    """Best-effort bio lookup for a user who just spoke in the group.

    The Bot API documents ChatFullInfo.bio for the other party in a private chat.
    Some getChat(user_id) lookups may return it for users known from group updates,
    but Telegram does not guarantee that for every group member. None means the
    bio was unavailable, so the bot must not assume that the user has no link.
    """
    if bot is None:
        return None

    now = time.monotonic()
    user_id = int(user_id)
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
        logger.info("Bio is not available from getChat for user %s: %s", user_id, exc)
        bio = None

    if BIO_CACHE_TTL_SECONDS > 0:
        with _user_bio_lock:
            _user_bio_cache[user_id] = (now, bio)
            # Keep memory bounded in long-running groups.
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


def _increment_warning(chat_id: int, user_id: int) -> int:
    key = (int(chat_id), int(user_id))
    with _warning_lock:
        _warning_counts[key] += 1
        return int(_warning_counts[key])


def _reset_warning(chat_id: int, user_id: int) -> None:
    with _warning_lock:
        _warning_counts[(int(chat_id), int(user_id))] = 0


def _delete_message(message) -> None:
    if bot is None or message is None:
        return
    try:
        bot.delete_message(message.chat.id, message.message_id)
    except Exception as exc:
        logger.warning("Could not delete message %s: %s", getattr(message, "message_id", "?"), exc)


def _send_warning(
    *,
    chat_id: int,
    user,
    reason: str,
    count: int,
    private_chat_id: Optional[int] = None,
    member_is_present: bool = True,
    reject_join_request: bool = False,
) -> None:
    """Send a warning. A flagged bio request is declined so the user can retry after fixing it."""
    if bot is None:
        return

    name = _get_user_name(user)
    user_link = f'<a href="tg://user?id={int(user.id)}">{name}</a>'

    if private_chat_id is not None:
        stage = f"{count} از {WARN_LIMIT}" if count < WARN_LIMIT else f"{count} از {WARN_LIMIT}+"
        if count < WARN_LIMIT:
            text = (
                "⚠️ <b>اخطار بیو گروه</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📌 دلیل: <b>{html.escape(reason)}</b>\n"
                f"🔢 تعداد اخطار: <b>{stage}</b>\n\n"
                "درخواست عضویت به‌دلیل وجود لینک در بیو رد شد. لینک را از بیو حذف کنید و دوباره درخواست عضویت بفرستید."
            )
        else:
            text = (
                "🚨 <b>اخطار پنجم بیو ثبت شد</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📌 دلیل: <b>{html.escape(reason)}</b>\n"
                f"🔢 تعداد اخطار: <b>{stage}</b>\n\n"
                "درخواست عضویت رد شد. چون هنوز عضو گروه نیستید، امکان ریپلای روی پیام گروهی و ارسال فرمان «سکوت» وجود ندارد. لینک را حذف کنید و دوباره درخواست بدهید."
            )
    elif reason == "وجود لینک در بیو":
        stage = f"{count} از {WARN_LIMIT}" if count < WARN_LIMIT else f"{count} از {WARN_LIMIT}+"
        if count < WARN_LIMIT:
            text = (
                "⚠️ <b>اخطار لینک در بیو</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"👤 کاربر: {user_link}\n"
                f"🔢 تعداد اخطار: <b>{stage}</b>\n\n"
                "🔗 در بیوی پروفایل شما لینک وجود دارد. لطفاً لینک بیوت را پاک کن.\n"
                "تا وقتی لینک در بیو باقی بماند، با پیام‌دادن در گروه اخطار ثبت می‌شود."
            )
        else:
            text = (
                "🚨 <b>اخطار پنجم لینک بیو</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"👤 کاربر: {user_link}\n"
                f"🔢 تعداد اخطار: <b>{stage}</b>\n\n"
                "🔗 لینک هنوز در بیوی شما وجود دارد؛ لطفاً آن را پاک کن.\n"
                "ریپلای «سکوت» روی پیام شما قرار گرفت؛ اجرای آن توسط ربات دیگر تضمین‌شده نیست."
            )
    elif count < WARN_LIMIT:
        text = (
            "⚠️ <b>اخطار رسمی گروه</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 کاربر: {user_link}\n"
            f"📌 دلیل: <b>{html.escape(reason)}</b>\n"
            f"🔢 تعداد اخطار: <b>{count} از {WARN_LIMIT}</b>\n\n"
            "لطفاً قوانین گروه را رعایت کنید."
        )
    else:
        text = (
            "🚨 <b>اخطار نهایی ثبت شد</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 کاربر: {user_link}\n"
            f"📌 دلیل: <b>{html.escape(reason)}</b>\n"
            f"🔢 تعداد اخطار: <b>{count} از {WARN_LIMIT}+</b>\n\n"
            "ریپلای «سکوت» در گروه قرار گرفت؛ اجرای آن توسط ربات دیگر تضمین‌شده نیست."
        )

    destination = private_chat_id if private_chat_id is not None else chat_id
    try:
        bot.send_message(
            destination,
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.warning("Could not send moderation notice to %s: %s", destination, exc)

    # Applicants are not group members, so the only safe automated action is
    # declining the pending join request after warning them in private.
    if private_chat_id is not None and (reject_join_request or count >= WARN_LIMIT):
        try:
            bot.decline_chat_join_request(chat_id, int(user.id))
        except Exception as exc:
            logger.warning("Could not decline join request for %s: %s", user.id, exc)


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
    """Delete violations 1-4; at the limit, preserve the message and reply «سکوت»."""
    count = _increment_warning(chat_id, int(user.id))

    # Keep the fifth (and later) trigger message: DigiBot requires a reply to
    # the offender's actual group message in order to identify the target.
    if message is not None and count < WARN_LIMIT:
        _delete_message(message)

    _send_warning(
        chat_id=chat_id,
        user=user,
        reason=reason,
        count=count,
        private_chat_id=private_chat_id,
        member_is_present=member_is_present,
        reject_join_request=reject_join_request,
    )

    if message is not None and member_is_present and count >= WARN_LIMIT and bot is not None:
        try:
            bot.send_message(
                chat_id,
                "سکوت",
                reply_to_message_id=message.message_id,
                allow_sending_without_reply=False,
            )
        except Exception as exc:
            logger.warning("Could not send DigiBot silence command: %s", exc)

    return count

# -----------------------------------------------------------------------------
# GIF / Telegram animation OCR
# -----------------------------------------------------------------------------


def _get_animation_file_id(message) -> Optional[str]:
    content_type = getattr(message, "content_type", "")
    if content_type == "animation" and getattr(message, "animation", None):
        return message.animation.file_id
    if content_type == "document" and getattr(message, "document", None):
        doc = message.document
        mime = (getattr(doc, "mime_type", "") or "").lower()
        file_name = (getattr(doc, "file_name", "") or "").lower()
        if mime == "image/gif" or file_name.endswith(".gif"):
            return doc.file_id
    if content_type == "sticker" and getattr(message, "sticker", None):
        return message.sticker.file_id
    return None


def extract_animation_text(message) -> str:
    """OCR visible text in GIFs and supported sticker formats; visual content is not classified."""
    if not OCR_ENABLED or bot is None:
        return ""

    file_id = _get_animation_file_id(message)
    if not file_id:
        return ""

    try:
        file_info = bot.get_file(file_id)
        file_size = int(getattr(file_info, "file_size", 0) or 0)
        if file_size and file_size > OCR_MAX_FILE_MB * 1024 * 1024:
            logger.info("Skipping OCR: animation is larger than %s MB", OCR_MAX_FILE_MB)
            return ""

        media_bytes = bot.download_file(file_info.file_path)
        if not media_bytes or len(media_bytes) > OCR_MAX_FILE_MB * 1024 * 1024:
            return ""

        # Lazy imports keep the bot's basic moderation available if OCR packages are absent.
        import pytesseract
        from PIL import Image

        recognized: list[str] = []
        remote_suffix = Path(file_info.file_path).suffix.lower()
        if remote_suffix == ".tgs":
            # Telegram animated vector stickers are gzipped Lottie JSON. Render
            # representative frames with rlottie, then OCR those frames.
            from rlottie_python import LottieAnimation

            with tempfile.TemporaryDirectory(prefix="group_guard_tgs_") as temp_dir:
                tgs_path = Path(temp_dir) / "sticker.tgs"
                tgs_path.write_bytes(media_bytes)
                with LottieAnimation.from_tgs(str(tgs_path)) as animation:
                    total_frames = max(1, int(animation.lottie_animation_get_totalframe()))
                    sample_count = min(OCR_MAX_FRAMES, total_frames)
                    if sample_count <= 1:
                        frame_numbers = [0]
                    else:
                        frame_numbers = sorted({
                            round(index * (total_frames - 1) / (sample_count - 1))
                            for index in range(sample_count)
                        })
                    for frame_number in frame_numbers:
                        try:
                            frame = animation.render_pillow_frame(frame_num=frame_number)
                            text = pytesseract.image_to_string(
                                frame.convert("RGB"),
                                lang="fas+eng",
                                config="--psm 6",
                                timeout=5,
                            )
                            if text and text.strip():
                                recognized.append(text.strip())
                        except Exception as exc:
                            logger.info("TGS OCR frame %s skipped: %s", frame_number, exc)
            return "\n".join(recognized)

        if remote_suffix == ".webp":
            try:
                with Image.open(io.BytesIO(media_bytes)) as sticker_image:
                    text = pytesseract.image_to_string(
                        sticker_image.convert("RGB"), lang="fas+eng", config="--psm 6", timeout=5
                    )
                return text.strip() if text else ""
            except Exception as exc:
                logger.info("Static sticker OCR skipped: %s", exc)
                return ""

        with tempfile.TemporaryDirectory(prefix="group_guard_ocr_") as temp_dir:
            temp_path = Path(temp_dir)
            suffix = remote_suffix if remote_suffix in {".gif", ".mp4", ".webm"} else ".mp4"
            input_path = temp_path / f"source{suffix}"
            input_path.write_bytes(media_bytes)
            output_pattern = str(temp_path / "frame_%02d.png")

            # Spread the sample frames across the full animation, instead of
            # inspecting only its first few seconds.
            duration = 0.0
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(input_path)],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                if probe.returncode == 0:
                    duration = float((probe.stdout or "").strip() or 0)
            except Exception:
                duration = 0.0
            sample_fps = min(4.0, OCR_MAX_FRAMES / max(duration, 0.5)) if duration else 1.0
            video_filter = f"fps={sample_fps:.6f},scale=900:-2"

            command = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
                "-i", str(input_path), "-vf", video_filter,
                "-frames:v", str(OCR_MAX_FRAMES), output_pattern,
            ]
            result = subprocess.run(command, capture_output=True, timeout=25, check=False)
            if result.returncode != 0:
                logger.info("ffmpeg could not decode the animation: %s", result.stderr[-300:].decode("utf-8", "ignore"))
                return ""

            frame_paths = sorted(temp_path.glob("frame_*.png"))[:OCR_MAX_FRAMES]
            for frame_path in frame_paths:
                try:
                    with Image.open(frame_path) as frame:
                        frame_rgb = frame.convert("RGB")
                        text = pytesseract.image_to_string(
                            frame_rgb,
                            lang="fas+eng",
                            config="--psm 6",
                            timeout=5,
                        )
                    if text and text.strip():
                        recognized.append(text.strip())
                except Exception as exc:
                    logger.info("OCR frame skipped: %s", exc)

        return "\n".join(recognized)
    except FileNotFoundError as exc:
        logger.warning("OCR dependency missing (ffmpeg/Tesseract): %s", exc)
    except Exception as exc:
        logger.warning("Animation OCR failed: %s", exc)
    return ""

# -----------------------------------------------------------------------------
# Message moderation
# -----------------------------------------------------------------------------


def moderate_message(message) -> None:
    if bot is None or not _is_group(message):
        return

    user = getattr(message, "from_user", None)
    if user is None or getattr(user, "is_bot", False):
        return

    # Administrators are exempt from automatic moderation.
    if _is_admin(message.chat.id, user.id):
        return

    # On a member's group message, try to retrieve their current profile bio.
    # If Telegram returns a bio containing a URL/username, warn on this message.
    # If Telegram omits the bio or denies the lookup, continue normal moderation.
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

    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if text.strip().startswith("/"):
        return

    reason = detect_prohibited(text)

    # OCR only reads visible text in media; a merely sexual-looking GIF/sticker
    # is not a violation unless its readable text targets family members.
    media_types = {"animation", "document", "sticker"}
    if reason is None and getattr(message, "content_type", "") in media_types and _get_animation_file_id(message):
        image_text = extract_animation_text(message)
        image_reason = detect_prohibited(image_text)
        if image_reason:
            reason = f"نوشته نامناسب درباره خانواده داخل رسانه ({image_reason})"

    if reason:
        register_violation(
            chat_id=message.chat.id,
            user=user,
            reason=reason,
            message=message,
            member_is_present=True,
        )

# -----------------------------------------------------------------------------
# Bot commands and updates
# -----------------------------------------------------------------------------


if bot is not None:

    @bot.message_handler(commands=["start", "help", "rules"])
    def command_help(message):
        help_text = (
            "🛡️ <b>گارد مدیریت گروه</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "ربات برای حفظ احترام و امنیت گروه فعال است.\n\n"
            "<b>قوانین خودکار</b>\n"
            "• فقط توهین‌های مربوط به بی‌غیرتی/بی‌ناموسی و صحبت نامناسب یا جنسی درباره خانواده ممنوع است.\n"
            "• گیف و استیکر جنسی به‌خودی‌خود تخلف نیست؛ فقط نوشته قابل‌خواندنِ خانوادگی بررسی می‌شود.\n"
            "• هنگام پیام‌دادن عضو، ربات تلاش می‌کند بیوی او را بررسی کند؛ اگر لینک را دریافت و پیدا کند، اخطار می‌دهد و از او می‌خواهد لینک بیو را پاک کند.\n"
            "• اگر تلگرام بیوی آن عضو را در اختیار ربات نگذارد، این بررسی برای او ممکن نیست؛ درخواست عضویت نیز جداگانه بررسی می‌شود.\n"
            f"• پس از <b>{WARN_LIMIT} اخطار</b>، ریپلای «سکوت» فرستاده می‌شود؛ برای دریافت آن، Bot-to-Bot Communication دیجی‌بات باید فعال باشد.\n\n"
            "<b>دستورات</b>\n"
            "<code>/warns</code> — مشاهده اخطارهای خود\n"
            "<code>/status</code> — وضعیت ربات\n"
            "<code>/resetwarn</code> — پاک‌کردن اخطار کاربر (مدیر، در پاسخ به پیام)"
        )
        bot.send_message(message.chat.id, help_text, parse_mode="HTML", disable_web_page_preview=True)

    @bot.message_handler(commands=["warns"])
    def command_warns(message):
        if not _is_group(message):
            bot.reply_to(message, "این دستور را داخل گروه اجرا کنید.")
            return
        user = message.from_user
        count = _warning_count(message.chat.id, user.id)
        bot.reply_to(
            message,
            f"📊 <b>وضعیت اخطار شما</b>\nاخطار ثبت‌شده: <b>{count} از {WARN_LIMIT}</b>",
            parse_mode="HTML",
        )

    @bot.message_handler(commands=["status"])
    def command_status(message):
        ocr_label = "فعال" if OCR_ENABLED else "غیرفعال"
        status_text = (
            "🛡️ <b>وضعیت گارد گروه</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ حد اخطار: <b>{WARN_LIMIT}</b>\n"
            "🔇 اقدام اخطار پنجم: <b>ارسال ریپلای «سکوت»</b>\n"
            f"🎞 بررسی نوشته GIF/GIF متحرک/TGS/WebM: <b>{ocr_label}</b>\n"
            f"👤 بررسی بیو با getChat: <b>فعال (کش {BIO_CACHE_TTL_SECONDS} ثانیه)</b>\n"
            "💾 ذخیره اخطارها: <b>فقط حافظه موقت ربات (بدون دیتابیس)</b>"
        )
        bot.send_message(message.chat.id, status_text, parse_mode="HTML")

    @bot.message_handler(commands=["resetwarn"])
    def command_reset_warn(message):
        if not _is_group(message):
            bot.reply_to(message, "این دستور را داخل گروه اجرا کنید.")
            return
        if not _is_admin(message.chat.id, message.from_user.id):
            bot.reply_to(message, "⛔ فقط مدیران گروه اجازه استفاده از این دستور را دارند.")
            return
        target = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        if target is None:
            bot.reply_to(message, "برای پاک‌کردن اخطار، این دستور را در پاسخ به پیام کاربر بفرستید.")
            return
        _reset_warning(message.chat.id, int(target.id))
        bot.reply_to(message, f"✅ اخطارهای {_get_user_name(target)} پاک شد.", parse_mode="HTML")

    @bot.message_handler(content_types=["text", "animation", "document", "sticker"])
    def handle_group_message(message):
        moderate_message(message)

    @bot.edited_message_handler(content_types=["text", "animation", "document", "sticker"])
    def handle_edited_group_message(message):
        moderate_message(message)

    @bot.chat_join_request_handler()
    def handle_join_request(join_request):
        """Check Telegram's supplied bio before admitting a join requester."""
        bio = getattr(join_request, "bio", None) or ""
        user = join_request.from_user
        chat_id = join_request.chat.id
        if contains_link(bio):
            # Decline each flagged request so the user can remove the link and retry.
            register_violation(
                chat_id=chat_id,
                user=user,
                reason="وجود لینک در بیو",
                private_chat_id=join_request.user_chat_id,
                member_is_present=False,
                reject_join_request=True,
            )
            return

        # Clean requests must be approved; otherwise they would remain pending forever.
        try:
            bot.approve_chat_join_request(chat_id, int(user.id))
        except Exception as exc:
            logger.warning("Could not approve clean join request for %s: %s", user.id, exc)


# -----------------------------------------------------------------------------
# Flask webhook
# -----------------------------------------------------------------------------


@app.get("/")
def home():
    return jsonify({"service": "Telegram Group Guard", "status": "online"})


@app.get("/health")
def health():
    return jsonify({"status": "ok", "bot_configured": bot is not None})


@app.post("/webhook/<path_secret>")
def telegram_webhook(path_secret: str):
    if bot is None:
        return jsonify({"error": "BOT_TOKEN is not configured"}), 503

    if not WEBHOOK_SECRET or path_secret != WEBHOOK_SECRET:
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
        # Return 200 to avoid Telegram retry storms for an update that repeatedly fails.
    return jsonify({"ok": True})


def configure_webhook() -> None:
    if bot is None:
        logger.error("BOT_TOKEN is missing. Add it to the Render environment variables.")
        return
    if not WEBHOOK_BASE_URL:
        logger.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL is missing; webhook was not configured yet.")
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
            allowed_updates=["message", "edited_message", "chat_join_request"],
            drop_pending_updates=False,
        )
        logger.info("Webhook configured: %s", result)
    except Exception as exc:
        logger.exception("Webhook setup failed: %s", exc)


configure_webhook()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
