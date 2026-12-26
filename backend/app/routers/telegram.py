import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import traceback
from typing import Any, Dict, Optional, Set
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import models
from ..config import settings
from ..database import SessionLocal, get_db
from ..dependencies import get_current_admin, get_current_owner, get_current_user
from ..services import ai_agent, telegram_bot

logger = logging.getLogger("archschool.telegram_router")

router = APIRouter(prefix="/telegram", tags=["telegram"])

_PROCESSED_UPDATE_IDS: Set[int] = set()
_IN_FLIGHT_UPDATE_IDS: Set[int] = set()
_MAX_PROCESSED_CACHE: int = 10000


def _is_duplicate_update(update_id: Optional[int]) -> bool:
    if not update_id:
        return False
    if update_id in _IN_FLIGHT_UPDATE_IDS or update_id in _PROCESSED_UPDATE_IDS:
        return True
    _IN_FLIGHT_UPDATE_IDS.add(update_id)
    return False


def _mark_update_completed(update_id: Optional[int]) -> None:
    if not update_id:
        return
    _IN_FLIGHT_UPDATE_IDS.discard(update_id)
    _PROCESSED_UPDATE_IDS.add(update_id)
    if len(_PROCESSED_UPDATE_IDS) > _MAX_PROCESSED_CACHE:
        try:
            _PROCESSED_UPDATE_IDS.pop()
        except KeyError:
            pass


class BotSettingsUpdate(BaseModel):
    bot_token: Optional[str] = None
    group_id: Optional[str] = None
    ai_provider: Optional[str] = None
    ai_api_key: Optional[str] = None
    ai_base_url: Optional[str] = None
    ai_model: Optional[str] = None
    gemini_api_key: Optional[str] = None
    bot_enabled: Optional[bool] = None
    ai_system_prompt: Optional[str] = None
    ai_persona_anchor: Optional[str] = None
    ai_followup_anchor: Optional[str] = None
    ai_temperature: Optional[float] = None
    ai_max_tokens: Optional[int] = None
    # Automated Event Triggers & Prompts
    notify_top1_enabled: Optional[bool] = None
    notify_top1_prompt: Optional[str] = None
    notify_new_assignment_enabled: Optional[bool] = None
    notify_new_assignment_prompt: Optional[str] = None
    notify_deadline_enabled: Optional[bool] = None
    notify_deadline_prompt: Optional[str] = None
    notify_overdue_pv_enabled: Optional[bool] = None
    notify_overdue_pv_prompt: Optional[str] = None
    notify_overdue_group_enabled: Optional[bool] = None
    notify_overdue_group_prompt: Optional[str] = None


class BotTestRequest(BaseModel):
    message: Optional[str] = None


class FetchModelsRequest(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    provider: Optional[str] = None


def _resolve_send_target(
    db: Session, query_str: str
) -> Tuple[Optional[str], Optional[models.User], Optional[str]]:
    """Resolve a target query from Owner's /send command into ('user'|'group', User|None, label)."""
    q = (query_str or "").strip().lstrip("@").lower()
    if not q:
        return (None, None, None)
    if q in ("گروه", "group", "گپ"):
        return ("group", None, "گروه کلاس")

    linked_users = (
        db.query(models.User)
        .filter(models.User.telegram_id.isnot(None))
        .all()
    )
    # 1. Exact match on username, telegram_username, telegram_id, or user id
    for u in linked_users:
        uname = (u.username or "").strip().lower()
        tname = (u.telegram_username or "").strip().lstrip("@").lower()
        if q == uname or (tname and q == tname) or q == str(u.telegram_id) or q == str(u.id):
            label = f"{u.username}" + (f" (@{u.telegram_username})" if u.telegram_username else "")
            return ("user", u, label)

    # 2. Partial match
    for u in linked_users:
        uname = (u.username or "").strip().lower()
        tname = (u.telegram_username or "").strip().lstrip("@").lower()
        if q in uname or (tname and q in tname):
            label = f"{u.username}" + (f" (@{u.telegram_username})" if u.telegram_username else "")
            return ("user", u, label)

    return (None, None, None)


def _build_send_target_keyboard(db: Session) -> Dict[str, Any]:
    """Build inline keyboard of linked users + class group for /send."""
    linked_users = (
        db.query(models.User)
        .filter(models.User.telegram_id.isnot(None))
        .order_by(models.User.username.asc())
        .all()
    )
    rows: List[List[Dict[str, str]]] = []
    current_row: List[Dict[str, str]] = []
    for u in linked_users:
        if models.is_owner(u):
            continue
        btn_label = f"👤 {u.username}" + (f" (@{u.telegram_username})" if u.telegram_username else "")
        current_row.append({"text": btn_label, "callback_data": f"send_pick:u:{u.id}"})
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    group_id = telegram_bot.get_bot_setting(db, "telegram_group_id")
    if group_id:
        rows.append([{"text": "📢 گروه کلاس", "callback_data": "send_pick:group"}])
    rows.append([{"text": "❌ لغو", "callback_data": "send_pick:cancel"}])
    return {"inline_keyboard": rows}


async def _execute_owner_send(
    db: Session,
    token: str,
    owner_chat_id: int,
    reply_to_msg_id: Optional[int],
    target_type: str,
    target_user: Optional[models.User],
    target_label: str,
    instruction: str,
) -> None:
    """Generate a message in the bot's own AI voice and send it to the target user or group."""
    asyncio.create_task(telegram_bot.send_chat_action(token, owner_chat_id, "typing"))

    if target_type == "group":
        dest_chat_id = telegram_bot.get_bot_setting(db, "telegram_group_id")
        if not dest_chat_id:
            await telegram_bot.send_telegram_message(
                token, owner_chat_id,
                "⚠️ شناسه گروه تلگرام هنوز در سیستم ثبت نشده است.",
                reply_to_message_id=reply_to_msg_id,
            )
            return
    else:
        if not target_user or not target_user.telegram_id:
            await telegram_bot.send_telegram_message(
                token, owner_chat_id,
                "⚠️ کاربر مورد نظر حساب تلگرام متصل ندارد.",
                reply_to_message_id=reply_to_msg_id,
            )
            return
        dest_chat_id = target_user.telegram_id

    generated_text, err_msg = await ai_agent.generate_bot_voice_message(
        db=db,
        instruction=instruction,
        target_user=target_user,
        is_group=(target_type == "group"),
    )
    if err_msg or not generated_text:
        await telegram_bot.send_telegram_message(
            token, owner_chat_id,
            err_msg or "⚠️ تولید پیام از زبان ربات با خطا مواجه شد.",
            reply_to_message_id=reply_to_msg_id,
        )
        return

    sent = await telegram_bot.send_telegram_message(
        token, dest_chat_id, generated_text, parse_mode="HTML", mirror_pv=False
    )
    if not sent:
        await telegram_bot.send_telegram_message(
            token, owner_chat_id,
            f"❌ ارسال پیام به <b>{target_label}</b> ناموفق بود (ممکن است کاربر ربات را استارت نکرده یا بلاک کرده باشد).",
            reply_to_message_id=reply_to_msg_id,
        )
        return

    # Save into target's chat history so the bot remembers what it said if they reply
    try:
        telegram_bot.save_chat_history(
            db, int(dest_chat_id), role="assistant", content=generated_text,
            user_id=target_user.id if target_user else None,
        )
    except Exception:
        pass

    safe_preview = generated_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    await telegram_bot.send_telegram_message(
        token, owner_chat_id,
        f"✅ <b>پیام با موفقیت از زبان خودِ ربات ارسال شد!</b>\n"
        f"👤 <b>مخاطب:</b> {target_label}\n\n"
        f"💬 <b>متن ارسالی:</b>\n<blockquote>{safe_preview}</blockquote>",
        parse_mode="HTML",
        reply_to_message_id=reply_to_msg_id,
        mirror_pv=False,
    )


async def _handle_telegram_update_logic(update: Dict[str, Any], db: Session) -> None:
    """Core update processor invoked in the background after 200 OK has been returned."""
    token = telegram_bot.get_bot_setting(db, "telegram_bot_token")
    ai_key = telegram_bot.get_bot_setting(db, "ai_api_key") or telegram_bot.get_bot_setting(db, "gemini_api_key")
    provider = telegram_bot.get_bot_setting(db, "ai_provider", "openrouter")
    def_base, def_model = telegram_bot.get_provider_defaults(provider)
    base_url = telegram_bot.get_bot_setting(db, "ai_base_url") or def_base
    model_name = telegram_bot.get_bot_setting(db, "ai_model") or def_model
    enabled = telegram_bot.get_bot_setting(db, "telegram_bot_enabled", "true").lower() in ("true", "1")

    if not token or not enabled:
        return

    # --- 0. Handle Inline Button Callback Queries (Wizard & Task Toggles) ---
    callback_query = update.get("callback_query")
    if callback_query:
        cb_id = callback_query.get("id")
        cb_data = callback_query.get("data", "")
        cb_from = callback_query.get("from", {})
        cb_from_id = cb_from.get("id")
        cb_msg = callback_query.get("message", {})
        cb_chat = cb_msg.get("chat", {})
        cb_chat_id = cb_chat.get("id")
        cb_msg_id = cb_msg.get("message_id")

        cb_user = db.query(models.User).filter(models.User.telegram_id == cb_from_id).first() if cb_from_id else None

        if cb_chat_id and telegram_bot.is_private_telegram_chat(cb_chat_id):
            action_desc = cb_data
            if cb_data.startswith("task_toggle:"):
                action_desc = f"تغییر وضعیت تکلیف (دکمه: {cb_data})"
            elif cb_data.startswith("wiz:"):
                action_desc = f"انتخاب در ویزارد ساخت تکلیف (دکمه: {cb_data})"
            elif cb_data.startswith("refresh_card:"):
                action_desc = f"درخواست تازه‌سازی نمودار (دکمه: {cb_data})"
            asyncio.create_task(
                telegram_bot.mirror_pv_to_owner(
                    telegram_id=cb_from_id,
                    telegram_username=cb_from.get("username"),
                    text=f"🔘 عملیات کاربر:\n<code>{action_desc}</code>",
                    direction="action",
                    token=token,
                )
            )

        from app.services import telegram_task_wizard
        if cb_data.startswith("wiz:"):
            await telegram_task_wizard.handle_wizard_callback(
                db, cb_user, cb_data, cb_chat_id, cb_msg_id, cb_id, token
            )
            return

        if cb_data.startswith("task_toggle:"):
            await telegram_task_wizard.handle_toggle_callback(
                db, cb_user, cb_data, cb_chat_id, cb_msg_id, cb_id, token
            )
            return

        if cb_data.startswith("refresh_card:"):
            from app.services import card_renderer
            parts = cb_data.split(":")
            c_type = parts[1] if len(parts) > 1 else "progress"
            t_uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) > 0 else (cb_user.id if cb_user else None)
            t_day = parts[3] if len(parts) > 3 and parts[3] else None
            target_u = db.query(models.User).filter(models.User.id == t_uid).first() if t_uid else cb_user

            await telegram_bot.answer_callback_query(token, cb_id, text="در حال به‌روزرسانی نمودار... 🔄")

            new_img, c_title, _ = card_renderer.generate_card(db, c_type, user=target_u, target_day=t_day)
            now_iran = (datetime.utcnow() + timedelta(hours=3.5)).strftime("%H:%M:%S")
            clean_title = re.sub(r'^[📊🏆📝📅\s]+', '', c_title).strip()
            new_caption = (
                f"📊 <b>{clean_title}</b>\n"
                f"────────────────────\n"
                f"🔄 اطلاعات و نمودار در ساعت <b>{now_iran}</b> با موفقیت همگام‌سازی و به‌روزرسانی شد.\n"
                f"────────────────────\n"
                f"⚡ <i>اپلیکیشن هوشمند ArchSchool</i>"
            )

            reply_kb = {
                "inline_keyboard": [
                    [{"text": "🔄 به‌روزرسانی نمودار", "callback_data": f"refresh_card:{c_type}:{t_uid or 0}:{t_day or ''}"}]
                ]
            }
            await telegram_bot.edit_telegram_photo(
                token, cb_chat_id, cb_msg_id, new_img, caption=new_caption, reply_markup=reply_kb
            )
            return

        if cb_data.startswith("send_pick:"):
            if not (cb_user and models.is_owner(cb_user)):
                await telegram_bot.answer_callback_query(token, cb_id, text="⛔ فقط مدیر ارشد مجاز است.", show_alert=True)
                return
            import json
            if cb_data == "send_pick:cancel":
                telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")
                await telegram_bot.answer_callback_query(token, cb_id, text="لغو شد.")
                await telegram_bot.edit_telegram_message(token, cb_chat_id, cb_msg_id, "❌ ارسال پیام لغو شد.")
                return
            if cb_data == "send_pick:group":
                state = {"target_type": "group", "target_user_id": None, "target_label": "گروه کلاس"}
            elif cb_data.startswith("send_pick:u:"):
                uid_str = cb_data.split(":", 2)[2]
                target_u = db.query(models.User).filter(models.User.id == int(uid_str)).first() if uid_str.isdigit() else None
                if not target_u:
                    await telegram_bot.answer_callback_query(token, cb_id, text="کاربر پیدا نشد.", show_alert=True)
                    return
                label = f"{target_u.username}" + (f" (@{target_u.telegram_username})" if target_u.telegram_username else "")
                state = {"target_type": "user", "target_user_id": target_u.id, "target_label": label}
            else:
                await telegram_bot.answer_callback_query(token, cb_id)
                return

            telegram_bot.set_bot_setting(db, "owner_send_wizard_state", json.dumps(state, ensure_ascii=False))
            await telegram_bot.answer_callback_query(token, cb_id)
            await telegram_bot.edit_telegram_message(
                token, cb_chat_id, cb_msg_id,
                f"✍️ قراره با زبون خودم به <b>{state['target_label']}</b> پیام بدم!\n\n"
                f"بهم بگو چی بهش بگم یا چیکار کنم؟\n"
                f"<i>(مثلاً: «تکالیف باقی‌مانده‌اش رو یادآوری کن» یا «رمز و یوزرنیمش که یادش رفته رو بفرست»)</i>\n\n"
                f"برای لغو، /cancel بفرست."
            )
            return

        await telegram_bot.answer_callback_query(token, cb_id)
        return

    # Only process standard messages; ignore edited_message to prevent duplicate replies
    message = update.get("message")
    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")
    from_user = message.get("from", {})
    from_id = from_user.get("id")
    from_username = from_user.get("username")
    text = (message.get("text") or message.get("caption") or "").strip()
    msg_id = message.get("message_id")

    if not text:
        if message.get("photo"):
            text = "[عکس ارسالی بدون کپشن]"
        elif message.get("voice"):
            text = "[پیام صوتی / ویس]"
        elif message.get("audio"):
            text = "[فایل صوتی]"
        elif message.get("document"):
            doc_name = message.get("document", {}).get("file_name", "فایل")
            text = f"[ارسال فایل: {doc_name}]"
        elif message.get("sticker"):
            text = f"[استیکر {message.get('sticker', {}).get('emoji', '')}]"

    if not text or not chat_id or not from_id:
        return

    # Find if sender is an authenticated ArchSchool user
    user = db.query(models.User).filter(models.User.telegram_id == from_id).first()

    # Auto-link user by telegram username or app username if not previously linked
    if not user and from_username:
        from sqlalchemy import func, or_
        matched = (
            db.query(models.User)
            .filter(
                or_(
                    func.lower(models.User.username) == from_username.lower(),
                    func.lower(models.User.telegram_username) == from_username.lower(),
                )
            )
            .first()
        )
        if matched and (not matched.telegram_id or matched.telegram_id == from_id):
            matched.telegram_id = from_id
            matched.telegram_username = from_username
            try:
                db.commit()
                user = matched
            except Exception:
                db.rollback()

    if user and models.is_owner(user) and chat_type == "private":
        telegram_bot.set_bot_setting(db, "owner_telegram_chat_id", str(chat_id))

    # Mirror any inbound message from private chats to the Owner's PV (if not the Owner)
    if chat_type == "private":
        asyncio.create_task(
            telegram_bot.mirror_pv_to_owner(
                telegram_id=from_id,
                telegram_username=from_username,
                text=text,
                direction="inbound",
                token=token,
            )
        )

    # --- 1. Handle Private Chat Linking & Commands ---
    if chat_type == "private":
        # Handle link token
        if text.startswith("arch_"):
            linked_user = telegram_bot.link_telegram_user(
                db, telegram_id=from_id, telegram_username=from_username, token=text
            )
            if linked_user:
                if models.is_owner(linked_user):
                    telegram_bot.set_bot_setting(db, "owner_telegram_chat_id", str(chat_id))
                reply = (
                    f"🎉 <b>ایول! حسابت با موفقیت وصل شد!</b>\n\n"
                    f"سلام <b>{linked_user.username}</b> عزیز! 🦁👋\n"
                    f"از الان من کاملاً می‌شناسمت و می‌دونم تو اپلیکیشن چه کارهایی داری.\n"
                    f"نقش کاربری شما: <b>{'مالک سیستم (Owner)' if models.is_owner(linked_user) else ('مدیر مدرسه' if linked_user.is_admin else 'دانش‌آموز')}</b>\n\n"
                    f"هر سوالی در مورد تکالیف، استریکت، یا رتبه‌بندی کلاس داشتی همینجا یا تو گروه ازم بپرس! 🔥⚡"
                )
            else:
                reply = (
                    "❌ <b>کد اتصال نامعتبر یا منقضی شده است!</b>\n\n"
                    "لطفاً وارد اپلیکیشن ArchSchool شده، به تب پروفایل بروید و روی دکمه 'دریافت کد اتصال به ربات' بزنید."
                )
            await telegram_bot.send_telegram_message(token, chat_id, reply)
            return

        if text == "/start":
            if user:
                owner_note = "\n\n💡 <i>به عنوان مدیر کل (Owner)، می‌توانید با ارسال دستور <code>/report</code> یا کلمه «گزارش» وضعیت لحظه‌ای منابع سرور و گزارش دقیق ارورها را دریافت کنید.</i>" if models.is_owner(user) else ""
                reply = (
                    f"سلام <b>{user.username}</b> عزیز! 🚀\n"
                    f"حساب شما متصل است. هر سوالی درباره درس‌ها، تکالیف و استریکت داری بپرس!{owner_note}"
                )
            else:
                reply = (
                    "سلام همکلاسی! 👋 به ربات هوشمند <b>ArchSchool</b> خوش اومدی! 🎒✨\n\n"
                    "برای اینکه بتونم کمکت کنم و وضعیت تکالیف و استریکت رو بگم:\n"
                    "۱. اپلیکیشن ArchSchool رو باز کن.\n"
                    "۲. برو تو تب پروفایل و کد اتصال تلگرام رو کپی کن.\n"
                    "۳. کد رو همینجا برام بفرست تا حسابت فعال بشه! 🔥"
                )
            await telegram_bot.send_telegram_message(token, chat_id, reply)
            return

        # Dedicated Owner VIP Command: Detailed System & Error Report
        is_owner_user = user and models.is_owner(user)
        is_report_req = any(k in text.lower() for k in ("/report", "/status", "/errors", "گزارش", "وضعیت سرور", "ارور", "ارورها", "خطاها"))
        if is_owner_user and is_report_req:
            report_msg = telegram_bot.build_owner_detailed_report(db)
            await telegram_bot.send_telegram_message(token, chat_id, report_msg, reply_to_message_id=msg_id)
            return

        # Dedicated Owner/Admin Command: Trigger Overdue Check
        if (is_owner_user or (user and user.is_admin)) and any(k in text.lower() for k in ("/check_overdue", "بررسی تکالیف", "چک تکالیف")):
            cnt = await telegram_bot.process_overdue_assignments(db, force=True)
            await telegram_bot.send_telegram_message(
                token, chat_id,
                f"🔄 بررسی تکالیف منقضی‌شده انجام شد. تعداد {cnt} تکلیف پیگیری و اعلام شد.",
                reply_to_message_id=msg_id
            )
            return

        # Dedicated Owner VIP Command: Force Resolve 503 Backlog
        if is_owner_user and any(k in text.lower() for k in ("/retry_503", "/resolve_503", "حل 503", "بررسی 503", "پاسخ 503", "پیام های مانده", "پیام‌های مانده")):
            cnt = await telegram_bot.resolve_pending_503_chats(db)
            await telegram_bot.send_telegram_message(
                token, chat_id,
                f"🔄 رسیدگی به پیام‌های معوقه ۵۰۳ انجام شد. تعداد {cnt} پیام معوقه با موفقیت پاسخ داده شدند.",
                reply_to_message_id=msg_id
            )
            return

        # Dedicated Owner VIP Command: /send (Send AI-voiced message to any student or group)
        if text.strip().startswith("/send"):
            if not is_owner_user:
                await telegram_bot.send_telegram_message(
                    token, chat_id, "⛔ دستور /send فقط مخصوص مدیر ارشد (Owner) است.", reply_to_message_id=msg_id
                )
                return

            import json
            raw_after = text.strip()[len("/send"):].strip()
            if raw_after.startswith("@"):
                parts = raw_after.split(None, 1)
            else:
                parts = raw_after.split(None, 1) if raw_after else []

            if not parts:
                telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")
                kb = _build_send_target_keyboard(db)
                await telegram_bot.send_telegram_message(
                    token, chat_id,
                    "📤 <b>ارسال پیام از زبان ربات</b>\n\n"
                    "مخاطب مورد نظر را انتخاب کنید (یا دستور را یکجا بنویسید، مثلاً:\n"
                    "<code>/send علی یادآوری کن تکلیف ریاضی مونده</code>):",
                    reply_to_message_id=msg_id,
                    reply_markup=kb,
                    mirror_pv=False,
                )
                return

            target_query = parts[0]
            instruction = parts[1].strip() if len(parts) > 1 else ""
            t_type, t_user, t_label = _resolve_send_target(db, target_query)
            if not t_type:
                kb = _build_send_target_keyboard(db)
                await telegram_bot.send_telegram_message(
                    token, chat_id,
                    f"⚠️ کاربری با نام «{target_query}» که به ربات متصل باشد پیدا نشد.\n"
                    "از لیست زیر مخاطب را انتخاب کنید:",
                    reply_to_message_id=msg_id,
                    reply_markup=kb,
                    mirror_pv=False,
                )
                return

            if instruction:
                telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")
                await _execute_owner_send(
                    db, token, chat_id, msg_id, t_type, t_user, t_label or "", instruction
                )
                return
            else:
                state = {
                    "target_type": t_type,
                    "target_user_id": t_user.id if t_user else None,
                    "target_label": t_label or "",
                }
                telegram_bot.set_bot_setting(db, "owner_send_wizard_state", json.dumps(state, ensure_ascii=False))
                await telegram_bot.send_telegram_message(
                    token, chat_id,
                    f"✍️ قراره با زبون خودم به <b>{t_label}</b> پیام بدم!\n\n"
                    f"بهم بگو چی بهش بگم یا چیکار کنم؟\n"
                    f"<i>(مثلاً: «تکالیف باقی‌مانده‌اش رو یادآوری کن» یا «رمز و یوزرنیمش که یادش رفته رو بفرست»)</i>\n\n"
                    f"برای لغو، /cancel بفرست.",
                    reply_to_message_id=msg_id,
                    mirror_pv=False,
                )
                return

        # Check if Owner is currently in the middle of an interactive /send instruction
        if is_owner_user:
            pending_send_raw = telegram_bot.get_bot_setting(db, "owner_send_wizard_state", "")
            if pending_send_raw:
                if text.strip().lower() in ("/cancel", "لغو", "انصراف"):
                    telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")
                    await telegram_bot.send_telegram_message(
                        token, chat_id, "❌ ارسال پیام لغو شد.", reply_to_message_id=msg_id, mirror_pv=False
                    )
                    return
                if not text.strip().startswith("/"):
                    import json
                    try:
                        st_data = json.loads(pending_send_raw)
                        telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")
                        t_type = st_data.get("target_type", "user")
                        t_uid = st_data.get("target_user_id")
                        t_label = st_data.get("target_label", "کاربر")
                        t_user = db.query(models.User).filter(models.User.id == t_uid).first() if t_uid else None
                        await _execute_owner_send(
                            db, token, chat_id, msg_id, t_type, t_user, t_label, text.strip()
                        )
                        return
                    except Exception:
                        telegram_bot.set_bot_setting(db, "owner_send_wizard_state", "")

    # --- 2. Handle Group Chat Mention / Reply Check ---
    elif chat_type in ("group", "supergroup"):
        # Auto-learn group_id if not configured
        if not telegram_bot.get_bot_setting(db, "telegram_group_id"):
            telegram_bot.set_bot_setting(db, "telegram_group_id", str(chat_id))

        # Log every group message into the rolling 150-message buffer for AI chat summarization
        if not from_user.get("is_bot") and not text.strip().startswith("/"):
            first_n = (from_user.get("first_name") or "").strip()
            last_n = (from_user.get("last_name") or "").strip()
            full_tg_name = f"{first_n} {last_n}".strip()
            sender_label = (user.username if user else None) or full_tg_name or from_username or "کاربر"
            telegram_bot.save_group_message(
                db=db,
                chat_id=chat_id,
                sender_id=from_id,
                sender_name=sender_label,
                sender_username=from_username,
                content=text,
            )

        # Fetch or resolve bot's own identity (id and username)
        bot_identity = await telegram_bot.get_or_sync_bot_identity(db, token)
        bot_id = bot_identity.get("id")
        bot_user = (bot_identity.get("username") or "").strip().lstrip("@")
        clean_bot_user = bot_user.lower()

        # 1. Check if the message is a reply specifically to THIS bot (not other bots or humans)
        is_reply_to_this_bot = False
        reply_to_message = message.get("reply_to_message")
        if reply_to_message and isinstance(reply_to_message, dict):
            reply_from = reply_to_message.get("from", {})
            reply_from_id = reply_from.get("id")
            reply_from_username = (reply_from.get("username") or "").strip().lstrip("@").lower()

            if bot_id and reply_from_id is not None and str(reply_from_id) == str(bot_id):
                is_reply_to_this_bot = True
            elif clean_bot_user and reply_from_username == clean_bot_user:
                is_reply_to_this_bot = True

        # 2. Check if THIS bot specifically is mentioned (not other users or other bots)
        bot_mentioned = False
        if clean_bot_user and f"@{clean_bot_user}" in text.lower():
            bot_mentioned = True

        for ent in message.get("entities", []):
            ent_type = ent.get("type")
            offset = ent.get("offset", 0)
            length = ent.get("length", 0)

            if ent_type == "mention" and length > 1:
                mentioned_token = text[offset : offset + length].strip().lstrip("@").lower()
                if clean_bot_user and mentioned_token == clean_bot_user:
                    bot_mentioned = True
            elif ent_type == "text_mention":
                mentioned_user = ent.get("user", {})
                if bot_id and str(mentioned_user.get("id")) == str(bot_id):
                    bot_mentioned = True

        # 3. Check slash commands in group:
        # If someone runs a command with @ (e.g. /report@ArchSchoolBot vs /help@OtherBot)
        is_command_for_this_bot = False
        if text.startswith("/"):
            cmd_token = text.split()[0]
            if "@" in cmd_token:
                target_bot = cmd_token.split("@", 1)[1].strip().lower()
                if clean_bot_user and target_bot == clean_bot_user:
                    is_command_for_this_bot = True
                else:
                    is_command_for_this_bot = False
            else:
                is_command_for_this_bot = True

        # Strict group filter: ONLY respond if specifically tagged, replied to, or addressed via slash command
        if not bot_mentioned and not is_reply_to_this_bot and not is_command_for_this_bot:
            return

        # Clean our bot's mention tag and bot command suffix from the prompt
        if clean_bot_user:
            text = re.sub(rf"@{re.escape(clean_bot_user)}\b", "", text, flags=re.IGNORECASE).strip()
            text = re.sub(rf"^(/[a-zA-Z0-9_]+)@{re.escape(clean_bot_user)}\b", r"\1", text, flags=re.IGNORECASE).strip()

        if not text:
            await telegram_bot.send_telegram_message(
                token, chat_id,
                "درود! بفرمایید، چطور می‌توانم کمکتان کنم؟ برای راهنمایی می‌توانید سوال خود را بپرسید یا از منو استفاده فرمایید.",
                reply_to_message_id=msg_id
            )
            return

        if text.strip().startswith("/send"):
            await telegram_bot.send_telegram_message(
                token, chat_id,
                "🔐 برای حفظ محرمانگی، دستور /send را فقط در چت خصوصی (پیوی) ربات استفاده کنید.",
                reply_to_message_id=msg_id
            )
            return

        # Group Chat 100-Message AI Summary Handler
        lower_grp = text.strip().lower()
        is_summary_req = (
            lower_grp.startswith("/summary")
            or any(
                k in lower_grp
                for k in (
                    "خلاصه چت",
                    "خلاصه گپ",
                    "خلاصه گفتگو",
                    "خلاصه پیام",
                    "چت رو خلاصه",
                    "گپ رو خلاصه",
                    "خلاصه ی چت",
                    "خلاصه‌ چت",
                    "۱۰۰ پیام",
                    "100 پیام",
                )
            )
        )
        if is_summary_req:
            asyncio.create_task(telegram_bot.send_chat_action(token, chat_id, "typing"))
            sum_queue_id: Optional[int] = None

            async def _notify_sum_queued() -> None:
                nonlocal sum_queue_id
                if sum_queue_id is not None:
                    return
                sum_queue_id = await telegram_bot.send_telegram_message_get_id(
                    token=token,
                    chat_id=chat_id,
                    text="⏳ در حال آماده‌سازی خلاصه چت گروه... سرور زیر بار ترافیک است، چند لحظه دیگر ارسال می‌شود.",
                    reply_to_message_id=msg_id,
                )

            summary_reply = await ai_agent.summarize_group_messages(
                db=db,
                chat_id=chat_id,
                limit=100,
                user_instruction=text,
                on_503_callback=_notify_sum_queued,
            )
            edited = False
            if sum_queue_id:
                edited = await telegram_bot.edit_telegram_message(
                    token, chat_id, sum_queue_id, summary_reply, parse_mode="HTML"
                )
            if not edited:
                await telegram_bot.send_telegram_message(
                    token, chat_id, summary_reply, parse_mode="HTML", reply_to_message_id=msg_id
                )
            return

    # --- 3. Clear Chat History Command ---
    if text.strip().lower() in ("/clear", "/reset", "پاکسازی حافظه", "شروع مجدد", "reset"):
        telegram_bot.clear_chat_history(db, chat_id)
        await telegram_bot.send_telegram_message(
            token, chat_id,
            "🧹 حافظه پیام‌های قبلی این گفتگو پاک شد. از این لحظه گفتگو با تنظیمات و پرامپت جدید آغاز می‌شود.",
            reply_to_message_id=msg_id
        )
        return

    # --- 4. Explicit Slash Command for Task Creation Wizard ---
    if text.startswith(("/new_assignment", "/add_assignment", "/new_task", "/add_task")):
        if not user:
            await telegram_bot.send_telegram_message(
                token, chat_id,
                "برای افزودن تکلیف باید ابتدا حساب کاربری خود را متصل کنید. کد اتصال را از تب پروفایل اپلیکیشن ارسال نمایید.",
                reply_to_message_id=msg_id
            )
            return
        if not (user.is_admin or user.role in ("admin", "owner")):
            await telegram_bot.send_telegram_message(
                token, chat_id,
                "فقط مدیران و معلمان مدرسه مجاز به افزودن تکلیف جدید هستند.",
                reply_to_message_id=msg_id
            )
            return

        from app.services import telegram_task_wizard
        await telegram_task_wizard.start_add_task_wizard(token, chat_id, user, reply_to_message_id=msg_id)
        return

    # --- 4. Direct Task Completion Interceptor (100% immune to LLM hallucination) ---
    is_toggle_cmd = any(k in text for k in (
        "تیک بزن", "تیک زدن", "تیک بردار", "تیکش رو بردار", "تیکش بردار",
        "تیکمو بزن", "تیکش کن", "تیکشو بزن", "تیک بزنم", "انجام شد", "انجام دادم", "انجامش دادم",
        "حل کردم", "حل شد", "تیک بخوره", "خوندم", "تموم کردم", "کامل کردم", "کامل شد"
    ))
    if is_toggle_cmd:
        action = "uncomplete" if any(w in text for w in ("بردار", "حذف", "برداشتن", "نکردم", "نزن")) else "complete"
        scope = "all" if any(w in text for w in ("همه", "تمام", "همشون", "همه‌شون", "همش", "همه‌اش", "همه رو")) else (
            "day" if any(d in text for d in ("شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "امروز", "فردا")) else "single"
        )
        target_day = ""
        if scope == "day":
            for d in ("شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "امروز", "فردا"):
                if d in text:
                    target_day = d
                    break

        res = ai_agent.execute_tool(
            "toggle_assignment_completion",
            {"action": action, "scope": scope, "assignment_query": text, "target_day": target_day},
            db,
            user,
        )

        if res.get("success"):
            titles = "، ".join(res.get("modified_titles", []))
            pct = res.get("new_completion_percentage", 0)
            streak = res.get("current_streak", 0)
            act_text = "انجام شد و تیک خورد" if action == "complete" else "تیک آن برداشته شد"
            reply_text = (
                f"🎉 <b>تکلیف {titles} با موفقیت {act_text}!</b> 🔥⚡\n\n"
                f"📊 درصد کل تکالیف انجام‌شده شما: <b>{pct}٪</b>\n"
                f"🔥 استریک جاری شما: <b>{streak} روز</b>\n\n"
                f"<i>برای جزئیات بیشتر و مشاهده نمودارها به اپلیکیشن ArchSchool مراجعه کنید.</i>"
            )
        else:
            err = res.get("error") or res.get("message") or "تکلیفی برای تیک زدن پیدا نشد."
            reply_text = f"⚠️ {err}"

        await telegram_bot.send_telegram_message(token, chat_id, reply_text, reply_to_message_id=msg_id)
        return

    # --- 4.5 Direct 'Who Completed Assignment' Interceptor (100% immune to LLM hallucination) ---
    is_who_completed_q = (
        any(w in text for w in ("کیا", "کی‌ها", "کی ها", "چه کسانی", "کدوم بچه‌ها", "کدام بچه‌ها"))
        and any(w in text for w in ("انجام دادن", "انجام داده", "انجام دادند", "تیک زدن", "تیک زده", "تیک زدند", "تیک زدنش", "حل کردن", "حل کرده", "نوشتن", "نوشته", "کامل کردن", "کامل کرده", "فرستادن", "فرستاده", "کامل شد"))
    ) or text.startswith(("/who", "/completions", "/check_task"))
    if is_who_completed_q:
        data = ai_agent.execute_check_assignment_completions(db, text)
        reply_text = ai_agent.format_assignment_completions_html(data)
        await telegram_bot.send_telegram_message(token, chat_id, reply_text, reply_to_message_id=msg_id)
        return

    # --- 5. Process prompt with Universal AI Agent (Handles queries, homework wizard, and visual cards dynamically) ---
    if not ai_key:
        await telegram_bot.send_telegram_message(
            token, chat_id, "⚠️ کلید هوش مصنوعی در سرور مدرسه هنوز تنظیم نشده است.", reply_to_message_id=msg_id
        )
        return

    # Fetch compact recent conversation memory (6 messages) for fast TTFT
    history = telegram_bot.get_chat_history(db, chat_id, limit=6)
    is_recent = telegram_bot.is_recent_conversation(db, chat_id, max_idle_minutes=120)

    # Instant visual feedback: send 'typing' action immediately to Telegram header
    asyncio.create_task(telegram_bot.send_chat_action(token, chat_id, "typing"))

    queue_msg_id: Optional[int] = None

    async def notify_user_queued() -> None:
        nonlocal queue_msg_id
        if queue_msg_id is not None:
            return
        queue_text = "⏳ پیامتان در صف پردازش قرار دارد و سرور زیر بار شدید ترافیک است. تا چند دقیقه دیگر پاسختان آماده و ارسال می‌شود..."
        queue_msg_id = await telegram_bot.send_telegram_message_get_id(
            token=token,
            chat_id=chat_id,
            text=queue_text,
            reply_to_message_id=msg_id,
        )

    ai_reply, ai_meta = await ai_agent.ask_universal_ai_agent(
        user_prompt=text,
        api_key=ai_key,
        db=db,
        base_url=base_url,
        model_name=model_name,
        current_user=user,
        conversation_history=history,
        is_recent=is_recent,
        on_503_callback=notify_user_queued,
        is_private_chat=(chat_type == "private"),
    )

    # Persist user prompt and assistant response to chat history for multi-turn sessions
    telegram_bot.save_chat_history(db, chat_id, role="user", content=text, user_id=user.id if user else None)
    telegram_bot.save_chat_history(db, chat_id, role="assistant", content=ai_reply, user_id=user.id if user else None)

    # Check if a visual screenshot card was rendered by the AI tool
    visual_card = ai_meta.get("visual_card")
    if visual_card and visual_card.get("image_path"):
        # If queue notification message exists, delete it so only the visual photo displays
        if queue_msg_id:
            await telegram_bot.delete_telegram_message(token, chat_id, queue_msg_id)

        c_type = visual_card.get("card_type", "progress")
        c_day = visual_card.get("target_day") or ""
        t_uid = user.id if user else 0
        photo_markup = {
            "inline_keyboard": [
                [{"text": "🔄 به‌روزرسانی نمودار", "callback_data": f"refresh_card:{c_type}:{t_uid}:{c_day}"}]
            ]
        }

        # Clean AI reply of any system paths, app/ prefixes or technical artifacts
        clean_ai = re.sub(
            r'(?:[a-zA-Z0-9_\-\.\/\\]*app[/\\][a-zA-Z0-9_\-\.\/\\]+|\b\S+\.png\b|\b[a-zA-Z]:[/\\]\S+|cache/\S+)',
            '',
            ai_reply
        ).strip()
        lines = [l.strip() for l in clean_ai.splitlines() if l.strip() and not l.strip().startswith("//")]
        if not lines:
            lines = ["گزارش و تحلیل لحظه‌ای عملکرد و تکالیف با موفقیت استعلام شد."]
        ai_body = "\n".join(lines[:3])

        card_title = visual_card.get("title") or "گزارش وضعیت"
        clean_title = re.sub(r'^[📊🏆📝📅\s]+', '', card_title).strip()
        icons = {"progress": "📊", "leaderboard": "🏆", "assignments": "📝", "schedule": "📅"}
        card_icon = icons.get((c_type or "").lower(), "📊")

        formatted_caption = (
            f"{card_icon} <b>{clean_title}</b>\n"
            f"────────────────────\n"
            f"{ai_body}\n"
            f"────────────────────\n"
            f"⚡ <i>اپلیکیشن هوشمند ArchSchool</i>"
        )

        sent_photo = await telegram_bot.send_telegram_photo(
            token=token,
            chat_id=chat_id,
            photo_path=visual_card["image_path"],
            caption=formatted_caption,
            parse_mode="HTML",
            reply_to_message_id=msg_id,
            reply_markup=photo_markup,
        )
        if not sent_photo:
            await telegram_bot.send_telegram_message(
                token,
                chat_id,
                formatted_caption,
                parse_mode="HTML",
                reply_to_message_id=msg_id,
            )
        return

    # Attach interactive action button ONLY if the AI model invoked the add homework wizard tool
    reply_markup = None
    if ai_meta.get("open_wizard"):
        from app.services import telegram_task_wizard
        reply_markup = telegram_task_wizard.build_step1_keyboard()

    # If user received queue notification due to 503, edit that message seamlessly into the final answer!
    edited_ok = False
    if queue_msg_id:
        edited_ok = await telegram_bot.edit_telegram_message(
            token, chat_id, queue_msg_id, ai_reply, parse_mode="HTML", reply_markup=reply_markup
        )

    if not edited_ok:
        await telegram_bot.send_telegram_message(
            token, chat_id, ai_reply, parse_mode="HTML", reply_to_message_id=msg_id, reply_markup=reply_markup
        )


async def _process_telegram_update_task(update: Dict[str, Any], update_id: Optional[int]) -> None:
    try:
        with SessionLocal() as db:
            await _handle_telegram_update_logic(update, db)
    except Exception as exc:
        logger.error("Error processing telegram update %s: %s", update_id, exc, exc_info=True)
        tb_str = traceback.format_exc()
        try:
            with SessionLocal() as err_db:
                telegram_bot.record_system_error(err_db, "telegram_update_crash", tb_str)
                token = telegram_bot.get_bot_setting(err_db, "telegram_bot_token")
                owner_chat_id = telegram_bot.get_bot_setting(err_db, "owner_telegram_chat_id")
                msg_dict = update.get("message") or update.get("callback_query", {}).get("message") or {}
                chat_id = msg_dict.get("chat", {}).get("id")
                msg_id = msg_dict.get("message_id")
                user_text = update.get("message", {}).get("text") or update.get("callback_query", {}).get("data") or ""

                if token and owner_chat_id:
                    owner_alert = (
                        f"🚨 <b>خطای بحرانی در پردازش ربات تلگرام</b>\n\n"
                        f"متن ارسالی کاربر: <code>{user_text[:120]}</code>\n\n"
                        f"<pre><code class=\"language-python\">{tb_str[:2500]}</code></pre>"
                    )
                    await telegram_bot.send_telegram_message(token, owner_chat_id, owner_alert, parse_mode="HTML")

                if token and chat_id:
                    await telegram_bot.send_telegram_message(
                        token,
                        chat_id,
                        "⚠️ متأسفانه در حین پردازش درخواست خطایی رخ داد. لاگ کامل خطا به مدیر سیستم ارسال شد.",
                        reply_to_message_id=msg_id,
                    )
        except Exception as notify_err:
            logger.error("Failed to dispatch owner crash notification: %s", notify_err)
    finally:
        _mark_update_completed(update_id)


@router.post("/webhook", include_in_schema=False)
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks):
    """Receives incoming updates from Telegram Webhook and acknowledges immediately (zero timeout/retry)."""
    try:
        update: Dict[str, Any] = await request.json()
    except Exception:
        return Response(status_code=400)

    update_id = update.get("update_id")
    if _is_duplicate_update(update_id):
        logger.info("Ignoring duplicate or in-flight update_id: %s", update_id)
        return {"ok": True}

    background_tasks.add_task(_process_telegram_update_task, update, update_id)
    return {"ok": True}


# --------------------------------------------------------------------------
# Owner & Settings Endpoints (Owner only)
# --------------------------------------------------------------------------

@router.get("/settings")
def get_settings(
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Retrieve Telegram bot and AI configuration (Owner only)."""
    return telegram_bot.get_all_bot_settings(db)


@router.put("/settings")
async def update_settings(
    payload: BotSettingsUpdate,
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Update Telegram bot and AI configuration (Owner only)."""
    if payload.bot_token is not None:
        token = payload.bot_token.strip()
        telegram_bot.set_bot_setting(db, "telegram_bot_token", token)
        if token:
            # Detect bot identity
            info = await telegram_bot.get_bot_identity(token)
            if info and "username" in info:
                telegram_bot.set_bot_setting(db, "telegram_bot_username", info["username"])

            # Setup webhook automatically
            host_url = getattr(settings, "HOST_URL", "https://archschool.vidxsepehr.ir").rstrip("/")
            webhook_url = f"{host_url}/api/v1/telegram/webhook"
            res = await telegram_bot.setup_telegram_webhook(token, webhook_url)
            logger.info("Auto-registered Telegram webhook: %s -> %s", webhook_url, res)

    if payload.group_id is not None:
        telegram_bot.set_bot_setting(db, "telegram_group_id", payload.group_id.strip())

    if payload.ai_provider is not None:
        telegram_bot.set_bot_setting(db, "ai_provider", payload.ai_provider.strip())

    if payload.ai_api_key is not None:
        telegram_bot.set_bot_setting(db, "ai_api_key", payload.ai_api_key.strip())
    elif payload.gemini_api_key is not None:
        telegram_bot.set_bot_setting(db, "ai_api_key", payload.gemini_api_key.strip())

    if payload.ai_base_url is not None:
        telegram_bot.set_bot_setting(db, "ai_base_url", payload.ai_base_url.strip())

    if payload.ai_model is not None:
        telegram_bot.set_bot_setting(db, "ai_model", payload.ai_model.strip())

    if payload.bot_enabled is not None:
        telegram_bot.set_bot_setting(
            db, "telegram_bot_enabled", "true" if payload.bot_enabled else "false"
        )

    if payload.ai_system_prompt is not None:
        telegram_bot.set_bot_setting(db, "ai_system_prompt", payload.ai_system_prompt.strip())
        telegram_bot.clear_chat_history(db)

    if payload.ai_persona_anchor is not None:
        telegram_bot.set_bot_setting(db, "ai_persona_anchor", payload.ai_persona_anchor.strip())
        telegram_bot.clear_chat_history(db)

    if payload.ai_followup_anchor is not None:
        telegram_bot.set_bot_setting(db, "ai_followup_anchor", payload.ai_followup_anchor.strip())

    if payload.ai_temperature is not None:
        telegram_bot.set_bot_setting(db, "ai_temperature", str(payload.ai_temperature))

    if payload.ai_max_tokens is not None:
        telegram_bot.set_bot_setting(db, "ai_max_tokens", str(payload.ai_max_tokens))

    # Event Triggers & Prompts
    if payload.notify_top1_enabled is not None:
        telegram_bot.set_bot_setting(db, "notify_top1_enabled", "true" if payload.notify_top1_enabled else "false")
    if payload.notify_top1_prompt is not None:
        telegram_bot.set_bot_setting(db, "notify_top1_prompt", payload.notify_top1_prompt.strip())

    if payload.notify_new_assignment_enabled is not None:
        telegram_bot.set_bot_setting(db, "notify_new_assignment_enabled", "true" if payload.notify_new_assignment_enabled else "false")
    if payload.notify_new_assignment_prompt is not None:
        telegram_bot.set_bot_setting(db, "notify_new_assignment_prompt", payload.notify_new_assignment_prompt.strip())

    if payload.notify_deadline_enabled is not None:
        telegram_bot.set_bot_setting(db, "notify_deadline_enabled", "true" if payload.notify_deadline_enabled else "false")
    if payload.notify_deadline_prompt is not None:
        telegram_bot.set_bot_setting(db, "notify_deadline_prompt", payload.notify_deadline_prompt.strip())

    if payload.notify_overdue_pv_enabled is not None:
        telegram_bot.set_bot_setting(db, "notify_overdue_pv_enabled", "true" if payload.notify_overdue_pv_enabled else "false")
    if payload.notify_overdue_pv_prompt is not None:
        telegram_bot.set_bot_setting(db, "notify_overdue_pv_prompt", payload.notify_overdue_pv_prompt.strip())

    if payload.notify_overdue_group_enabled is not None:
        telegram_bot.set_bot_setting(db, "notify_overdue_group_enabled", "true" if payload.notify_overdue_group_enabled else "false")
    if payload.notify_overdue_group_prompt is not None:
        telegram_bot.set_bot_setting(db, "notify_overdue_group_prompt", payload.notify_overdue_group_prompt.strip())

    # Invalidate in-memory prompt cache so new settings apply immediately
    from app.services import ai_agent
    ai_agent.invalidate_prompt_cache()

    return {"ok": True, "settings": telegram_bot.get_all_bot_settings(db)}


@router.post("/reset-prompt")
def reset_prompt(
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Reset AI system prompt and anchors back to default prompts (Owner only)."""
    settings = telegram_bot.reset_bot_prompts(db)
    telegram_bot.clear_chat_history(db)
    from app.services import ai_agent
    ai_agent.invalidate_prompt_cache()
    return {"ok": True, "settings": settings}


@router.post("/clear-history")
def clear_bot_history(
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Clear all Telegram bot conversation history (Owner only)."""
    deleted_count = telegram_bot.clear_chat_history(db)
    return {"ok": True, "deleted_count": deleted_count}


@router.get("/default-prompts")
def get_default_prompts(
    owner: models.User = Depends(get_current_owner),
):
    """Retrieve default baseline prompts without altering database (Owner only)."""
    from ..prompts import default_prompts
    return {
        "ai_system_prompt": default_prompts.DEFAULT_SYSTEM_PROMPT,
        "ai_persona_anchor": default_prompts.DEFAULT_PERSONA_ANCHOR,
        "ai_followup_anchor": default_prompts.DEFAULT_FOLLOWUP_ANCHOR,
        "ai_temperature": default_prompts.DEFAULT_TEMPERATURE,
        "ai_max_tokens": default_prompts.DEFAULT_MAX_TOKENS,
    }


@router.post("/test")
async def test_telegram(
    payload: BotTestRequest,
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Send a test message to the configured group and verify bot & AI API (Owner only)."""
    token = telegram_bot.get_bot_setting(db, "telegram_bot_token")
    group_id = telegram_bot.get_bot_setting(db, "telegram_group_id")
    ai_key = telegram_bot.get_bot_setting(db, "ai_api_key") or telegram_bot.get_bot_setting(db, "gemini_api_key")
    provider = telegram_bot.get_bot_setting(db, "ai_provider", "openrouter")
    def_base, def_model = telegram_bot.get_provider_defaults(provider)
    base_url = telegram_bot.get_bot_setting(db, "ai_base_url") or def_base
    model_name = telegram_bot.get_bot_setting(db, "ai_model") or def_model

    if not token:
        raise HTTPException(status_code=400, detail="توکن ربات تلگرام تنظیم نشده است.")

    # 1. Test Bot Token
    identity = await telegram_bot.get_bot_identity(token)
    if not identity:
        raise HTTPException(status_code=400, detail="توکن تلگرام نامعتبر است یا ارتباط برقرار نشد.")

    # 2. Test AI API Key if present
    ai_status = "تنظیم نشده"
    if ai_key:
        test_ai, _ = await ai_agent.ask_universal_ai_agent(
            user_prompt="یک پیام کوتاه تستی و سلام بگو",
            api_key=ai_key,
            db=db,
            base_url=base_url,
            model_name=model_name,
            current_user=owner,
        )
        test_ai_str = str(test_ai or "")
        ai_status = "متصل و فعال" if not test_ai_str.startswith("⚠️") else f"خطا: {test_ai_str}"

    # 3. Test sending message to group if group_id is present
    group_sent = False
    if group_id:
        test_msg = payload.message or (
            f"🤖 <b>تست اتصال ربات تلگرام ArchSchool</b> ✨\n\n"
            f"ربات <b>@{identity.get('username')}</b> با موفقیت به سرور متصل شد!\n"
            f"ارائه‌دهنده هوش مصنوعی: <code>{model_name}</code> ({ai_status})\n"
            f"ارسال شده توسط مالک سیستم: <b>{owner.username}</b>"
        )
        group_sent = await telegram_bot.send_telegram_message(token, group_id, test_msg)

    return {
        "ok": True,
        "bot_username": identity.get("username"),
        "bot_first_name": identity.get("first_name"),
        "ai_status": ai_status,
        "group_message_sent": group_sent,
    }


@router.post("/models")
async def get_available_models(
    payload: FetchModelsRequest,
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Dynamically query available chat models from the given provider's /models endpoint."""
    key = (
        payload.api_key
        or telegram_bot.get_bot_setting(db, "ai_api_key")
        or telegram_bot.get_bot_setting(db, "gemini_api_key")
    )
    provider = payload.provider or telegram_bot.get_bot_setting(db, "ai_provider", "openrouter")
    def_base, _ = telegram_bot.get_provider_defaults(provider)
    base_url = payload.base_url or telegram_bot.get_bot_setting(db, "ai_base_url") or def_base

    if not key or not key.strip():
        return {"ok": False, "models": [], "error": "کلید API وارد نشده است."}

    models_list = await telegram_bot.fetch_provider_models(key.strip(), base_url.strip())
    return {"ok": True, "models": models_list}


# --------------------------------------------------------------------------
# User Link Token Endpoints
# --------------------------------------------------------------------------

@router.get("/token")
def get_user_token(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Get the current user's link token or generate one if not present."""
    token = current_user.telegram_link_token
    if not token and not current_user.telegram_id:
        token = telegram_bot.generate_user_link_token(db, current_user)

    return {
        "token": token,
        "is_linked": bool(current_user.telegram_id),
        "telegram_username": current_user.telegram_username,
        "telegram_id": current_user.telegram_id,
    }


@router.post("/token/revoke")
def revoke_user_token(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Unlink current telegram connection and generate a new secret link token."""
    telegram_bot.unlink_telegram_user(db, current_user)
    new_token = telegram_bot.generate_user_link_token(db, current_user)
    return {
        "token": new_token,
        "is_linked": False,
        "telegram_username": None,
    }


@router.post("/resolve-503-backlog")
async def resolve_503_backlog_endpoint(
    db: Session = Depends(get_db),
    owner: models.User = Depends(get_current_owner),
):
    """Admin endpoint to find all conversations whose last message received a 503 error,
    and process/deliver their answers immediately."""
    count = await telegram_bot.resolve_pending_503_chats(db)
    return {"ok": True, "resolved_chats": count}
