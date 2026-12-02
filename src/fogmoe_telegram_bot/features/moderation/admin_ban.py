"""管理员一键封禁：验证消息、垃圾信息警告和举报私聊上的「封禁」「解除封禁」按钮，以及警告上的「原文」「加入白名单」按钮。

只有群主和能封禁成员的管理员能点。管理员手动封禁是永久的（自动处罚是 24 小时），封禁时一并删掉对方的加群消息；
从举报私聊里封禁还会删掉被举报的消息，并在群里发移出公告。在群里的按钮上封禁时，改写那条消息本身，不另发公告。
同一个人可能有好几个封禁按钮（每位管理员的私聊、每条警告各一个）：对方已经被封禁时不再封禁、不再发公告，只去掉按钮。
「原文」用回调弹框显示被自动删除的消息，只有点的人看得到，也不记进对方的 AI 对话记录；原文在 `operations/deleted_messages.py`。
「加入白名单」用于误删：之后不再检测对方的消息，警告后面记一句，按钮换成「移出白名单」，点错了可以马上撤销。

按钮与文案在 `admin_ban_views.py`，封禁本身在 `spam_strikes.ban` / `spam_strikes.kick`，白名单在 `spam_whitelist.py`。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from telegram import InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

from fogmoe_telegram_bot.core.redaction import log_exception
from fogmoe_telegram_bot.core.telegram_history import suppress_telegram_history
from fogmoe_telegram_bot.features.moderation import admin_ban_views as views
from fogmoe_telegram_bot.features.moderation import spam_control_views, spam_strikes, spam_whitelist
from fogmoe_telegram_bot.features.moderation.admin_ban_views import AdminAction
from fogmoe_telegram_bot.features.moderation.operations import deleted_messages, verify_game
from fogmoe_telegram_bot.features.moderation.operations import member_verify as verification
from fogmoe_telegram_bot.features.moderation.operations.spam_whitelist import AddStatus

logger = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
# 正在处理的封禁（群, 用户）：两位管理员同时点、或者连点两下时只处理一次
_BANNING: set[tuple[int, int]] = set()


def is_basic_group(chat_id: int) -> bool:
    """普通群（非超级群）；超级群的 chat id 以 -100 开头。"""
    return not str(chat_id).startswith("-100")


def can_ban(member: Any) -> bool:
    """点按钮的人是群主，或者是能封禁成员的管理员。"""
    if member.status == "creator":
        return True
    return member.status == "administrator" and bool(getattr(member, "can_restrict_members", False))


async def delete_message(bot: Any, chat_id: int, message_id: int) -> bool:
    """删除消息；消息已经不在时也算删掉。"""
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError as exc:
        if "not found" in str(exc).lower():
            return True
        logger.warning("删除群 %s 的消息 %s 失败: %s", chat_id, message_id, exc)
        return False
    return True


async def _ban_from_dm(bot: Any, action: AdminAction, admin_html: str, text_html: str) -> tuple[str, InlineKeyboardMarkup] | None:
    """举报私聊里的封禁：删消息、永久封禁、群里发公告。失败返回 None。"""
    deleted = action.message_id is None or await delete_message(bot, action.chat_id, action.message_id)
    sender = views.neutral_mention(action.user_id)
    banned = await spam_strikes.kick(
        bot,
        action.chat_id,
        action.user_id,
        sender,
        basic_group=is_basic_group(action.chat_id),
        offense=views.admin_offense(sender),
        seconds=None,
    )
    if not banned:
        return None
    return (
        f"{text_html}\n\n{views.dm_banned_line(admin_html, deleted, is_basic_group(action.chat_id))}",
        views.unban_keyboard(action.chat_id, action.user_id),
    )


async def _ban_in_group(
    bot: Any, action: AdminAction, admin_html: str, message: Any
) -> tuple[str, InlineKeyboardMarkup] | None:
    """群里验证消息或警告上的封禁：永久封禁，改写这条消息。失败返回 None。"""
    if await spam_strikes.ban(bot, action.chat_id, action.user_id, seconds=None) is not None:
        return None
    keyboard = views.unban_keyboard(action.chat_id, action.user_id, view=views.view_button_of(message.reply_markup))
    basic_group = is_basic_group(action.chat_id)
    message_id, text_html = message.message_id, message.text_html
    # 验证消息：结束这一轮验证，免得到点又处理一次；整条消息换成封禁结果
    if await verification.find_round_message(action.user_id, action.chat_id) == message_id:
        await verification.claim_round(action.user_id, action.chat_id, message_id)
        verify_game.GAMES.drop(action.chat_id, action.user_id, message_id)
        return views.verify_banned_text(action.user_id, admin_html, basic_group), keyboard
    return f"{text_html}\n\n{views.group_banned_line(admin_html, basic_group)}", keyboard


async def _unban(bot: Any, action: AdminAction, admin_html: str, message: Any) -> tuple[str, InlineKeyboardMarkup | None] | None:
    """解除封禁：去掉按钮，警告上原有的「原文」留着。失败返回 None。"""
    try:
        await bot.unban_chat_member(chat_id=action.chat_id, user_id=action.user_id, only_if_banned=True)
    except TelegramError as exc:
        logger.warning("解除群 %s 用户 %s 的封禁失败: %s", action.chat_id, action.user_id, exc)
        return None
    view = views.view_button_of(message.reply_markup)
    return f"{message.text_html}\n\n{views.unbanned_line(admin_html)}", InlineKeyboardMarkup([[view]]) if view else None


async def admin_ban_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    message = query.message
    action = views.parse_action(query.data)
    if action is None or not views.offered(getattr(message, "reply_markup", None), query.data):
        await query.answer(views.STALE_BUTTON, show_alert=True)
        return
    if action.kind == "unban" and action.until and time.time() >= action.until:
        await query.answer(views.UNBAN_EXPIRED, show_alert=True)
        try:
            # 只去掉过期的解除封禁按钮；消息没删掉时的「查看消息」还要留着
            await query.edit_message_reply_markup(reply_markup=views.without_button(message.reply_markup, query.data))
        except TelegramError as exc:
            logger.info("移除过期的解除封禁按钮失败: %s", exc)
        return
    try:
        member = await context.bot.get_chat_member(action.chat_id, query.from_user.id)
    except TelegramError as exc:
        logger.warning("确认群 %s 的管理员 %s 失败: %s", action.chat_id, query.from_user.id, exc)
        await query.answer(views.LOOKUP_FAILED, show_alert=True)
        return
    if not can_ban(member):
        await query.answer(views.NOT_ALLOWED, show_alert=True)
        return
    if action.kind == "view":
        original = deleted_messages.ORIGINALS.get(action.chat_id, action.message_id)
        # 弹框默认会记进点按钮的人的 AI 对话记录；原文只给管理员看一眼，不能借此存进数据库
        with suppress_telegram_history():
            await query.answer(views.original_popup(original), show_alert=True)
        return

    if action.kind == "trust":
        await _trust(query, context.bot, action)
        return
    if action.kind == "untrust":
        await _untrust(query, action)
        return
    if action.kind == "unban":
        await _apply(query, context.bot, action)
        return
    key = (action.chat_id, action.user_id)
    if key in _BANNING:
        await query.answer(views.BAN_IN_PROGRESS)
        return
    _BANNING.add(key)
    try:
        if await spam_strikes.already_removed(
            context.bot, action.chat_id, action.user_id, basic_group=is_basic_group(action.chat_id)
        ):
            await _already_banned(query, context.bot, action)
        else:
            await _apply(query, context.bot, action)
    finally:
        _BANNING.discard(key)


async def _apply(query: Any, bot: Any, action: AdminAction) -> None:
    """执行封禁或解除封禁，并改写按钮所在的消息。"""
    message = query.message
    admin_html = query.from_user.mention_html()
    if action.kind == "unban":
        result = await _unban(bot, action, admin_html, message)
        failure = views.UNBAN_FAILED
    elif message.chat.type == "private":
        result = await _ban_from_dm(bot, action, admin_html, message.text_html)
        failure = views.BAN_FAILED
    else:
        result = await _ban_in_group(bot, action, admin_html, message)
        failure = views.BAN_FAILED
    if result is None:
        await query.answer(failure, show_alert=True)  # 保留原来的按钮，可以再试
        return

    await query.answer()
    text, keyboard = result
    await _edit(query, text, keyboard)


async def _edit(query: Any, text: str, keyboard: InlineKeyboardMarkup | None) -> None:
    """改写按钮所在的消息；失败只记日志，操作本身已经生效。"""
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
    except TelegramError as exc:
        logger.warning("更新管理员按钮所在的消息失败: %s", exc)


async def _edit_keyboard(query: Any, keyboard: InlineKeyboardMarkup | None) -> None:
    try:
        await query.edit_message_reply_markup(reply_markup=keyboard)
    except TelegramError as exc:
        logger.info("更新管理员按钮失败: %s", exc)


async def _trust(query: Any, bot: Any, action: AdminAction) -> None:
    """警告上的「加入白名单」：警告后面记一句，按钮换成「移出白名单」，原有的「原文」留着。
    别人已经加过时只弹框说明、换按钮；名单满了时保留原来的按钮。"""
    message = query.message
    name = spam_whitelist.display_name(await spam_whitelist.lookup_user(bot, action.chat_id, action.user_id))
    try:
        status = await spam_whitelist.trust(action.chat_id, action.user_id, added_by=query.from_user.id, name=name)
    except Exception as exc:
        # 数据库异常里带着 SQL 参数（对方的名字），经 log_exception 脱敏后再记
        log_exception(logger, f"加入白名单失败（群 {action.chat_id}，用户 {action.user_id}）", exc)
        await query.answer(views.WHITELIST_FAILED, show_alert=True)
        return
    if status is AddStatus.LIMIT_REACHED:
        await query.answer(spam_control_views.WHITELIST_FULL, show_alert=True)
        return
    keyboard = views.trusted_keyboard(action.chat_id, action.user_id, views.view_button_of(message.reply_markup))
    if status is AddStatus.ALREADY_LISTED:
        await query.answer(views.ALREADY_TRUSTED, show_alert=True)
        await _edit_keyboard(query, keyboard)
        return
    await query.answer()
    await _edit(query, f"{message.text_html}\n\n{views.trusted_line(query.from_user.mention_html())}", keyboard)


async def _untrust(query: Any, action: AdminAction) -> None:
    """「移出白名单」：警告后面记一句，按钮恢复成封禁和加入白名单（点错白名单时还能接着封禁）。"""
    message = query.message
    try:
        removed = await spam_whitelist.untrust(action.chat_id, action.user_id)
    except Exception as exc:
        log_exception(logger, f"移出白名单失败（群 {action.chat_id}，用户 {action.user_id}）", exc)
        await query.answer(views.WHITELIST_FAILED, show_alert=True)
        return
    keyboard = views.person_keyboard(action.chat_id, action.user_id, views.view_button_of(message.reply_markup))
    if not removed:
        await query.answer(views.NOT_TRUSTED, show_alert=True)
        await _edit_keyboard(query, keyboard)
        return
    await query.answer()
    await _edit(query, f"{message.text_html}\n\n{views.untrusted_line(query.from_user.mention_html())}", keyboard)


async def _already_banned(query: Any, bot: Any, action: AdminAction) -> None:
    """对方已经被封禁（别的管理员、别的按钮或自动处罚先处理了）：不再封禁，群里也不再发公告，只去掉这个按钮
    （警告上的「加入白名单」也一并去掉）。举报私聊里的按钮照样删掉被举报的消息。"""
    message = query.message
    basic_group = is_basic_group(action.chat_id)
    remaining = views.without_button(
        message.reply_markup, query.data, views.trust_data(action.chat_id, action.user_id)
    )
    try:
        if message.chat.type != "private":
            await query.answer(views.already_banned_popup(basic_group), show_alert=True)
            await query.edit_message_reply_markup(reply_markup=remaining)
            return
        deleted = action.message_id is None or await delete_message(bot, action.chat_id, action.message_id)
        await query.answer()
        await query.edit_message_text(
            f"{message.text_html}\n\n{views.dm_already_banned_line(deleted, basic_group)}",
            parse_mode=ParseMode.HTML,
            reply_markup=None if deleted else remaining,  # 消息没删掉时留着「查看消息」
            link_preview_options=NO_PREVIEW,
        )
    except TelegramError as exc:
        logger.warning("更新已封禁用户的按钮所在的消息失败: %s", exc)


def setup_admin_ban_handlers(application) -> None:
    application.add_handler(CallbackQueryHandler(admin_ban_callback, pattern=rf"^{views.CALLBACK_PREFIX}:"))
