"""垃圾信息过滤的白名单：`/spam whitelist` 命令，以及与警告上「加入白名单」按钮（`admin_ban.py`）共用的部分。Telegram 适配层。

白名单里的成员和管理员一样，发的消息不经过垃圾信息过滤。人数上限与缓存在 `operations/spam_whitelist.py`，
文案在 `spam_control_views.py`。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from telegram import Message, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from fogmoe_telegram_bot.core.redaction import report_error
from fogmoe_telegram_bot.features.moderation import spam_control_views as views
from fogmoe_telegram_bot.features.moderation import spam_strikes
from fogmoe_telegram_bot.features.moderation.operations import spam_whitelist as whitelist
from fogmoe_telegram_bot.features.moderation.operations.spam_whitelist import AddStatus

logger = logging.getLogger(__name__)

# Telegram 的用户 id 最多 52 位，更大的数字一定是写错了
MAX_USER_ID = 2**52


async def trust(chat_id: int, user_id: int, *, added_by: int, name: str | None) -> AddStatus:
    """把成员加入白名单，`name` 是列表里显示的名字（可以没有）。加入之后（或者本来就在名单里）清掉对方
    窗口内的处罚次数：管理员认定是误删，这几次不该再算进移出群组的次数。数据库出错时抛出。"""
    status = await whitelist.add_member(chat_id, user_id, user_name=name, added_by=added_by)
    if status is not AddStatus.LIMIT_REACHED:
        spam_strikes.TRACKER.clear(chat_id, user_id)
    return status


async def untrust(chat_id: int, user_id: int) -> bool:
    """移出白名单；本来就不在名单里时返回 False。数据库出错时抛出。"""
    return await whitelist.remove_member(chat_id, user_id)


async def lookup_user(bot: Any, chat_id: int, user_id: int) -> Any:
    """成员的 Telegram 账号（现在的名字、是不是机器人）；读不到时返回 None，不影响加入。"""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError as exc:
        logger.info("读取成员资料失败（群 %s，用户 %s）: %s", chat_id, user_id, exc)
        return None
    return getattr(member, "user", None)


def display_name(user: Any) -> str | None:
    """白名单列表里显示的名字；没读到账号时为 None。"""
    return getattr(user, "full_name", None) or None


async def sender_is_whitelisted(message: Any) -> bool:
    """消息的发送者在不在本群的白名单里。白名单只记个人：以频道或群的身份发言、机器人自己发的消息不算；
    访客 bot 的回复看 @ 它的人。"""
    user_id = spam_strikes.strike_target(message)
    return user_id is not None and await whitelist.is_whitelisted(message.chat_id, user_id)


def parse_user_id(text: str) -> int | None:
    """命令里写的用户 ID：正整数（群和频道的 id 是负数）。"""
    if not text.isdecimal():
        return None
    value = int(text)
    return value if 0 < value < MAX_USER_ID else None


def replied_message(message: Message) -> Message | None:
    """命令回复的那条消息。论坛话题里没有回复任何消息时，Telegram 把建话题的服务消息当作被回复的消息，不算。"""
    replied = message.reply_to_message
    if replied is None or replied.forum_topic_created is not None:
        return None
    return replied


async def whitelist_command(update: Update, context: ContextTypes.DEFAULT_TYPE, args: Sequence[str]) -> None:
    """`/spam whitelist [add|del] [用户ID]`，add 与 del 也可以回复对方的消息；调用方已经确认是群组、发命令的是管理员。"""
    message, chat, admin = update.message, update.effective_chat, update.effective_user
    if message is None or chat is None or admin is None:
        return  # 编辑过的命令不再执行一次
    action = args[0].lower() if args else "list"
    if action not in ("list", "add", "del"):
        await message.reply_text(views.WHITELIST_USAGE)
        return
    chat_id = chat.id
    try:
        if action == "list":
            entries = await whitelist.list_members(chat_id)
            await message.reply_text(views.whitelist_text(entries), parse_mode=ParseMode.HTML)
            return

        name: str | None = None
        if len(args) > 1:
            user_id = parse_user_id(args[1])
            if user_id is None:
                await message.reply_text(views.WHITELIST_BAD_ID)
                return
            if action == "add":
                # 机器人永远对不上白名单（见 sender_is_whitelisted），加进去只会白占名额；移出不查，旧记录照样能删
                user = await lookup_user(context.bot, chat_id, user_id)
                if getattr(user, "is_bot", False):
                    await message.reply_text(views.WHITELIST_BOT)
                    return
                name = display_name(user)
        else:
            replied = replied_message(message)
            if replied is None:
                await message.reply_text(views.WHITELIST_USAGE)
                return
            target = spam_strikes.strike_target(replied)
            if target is None:
                await message.reply_text(views.WHITELIST_NOT_PERSON)
                return
            user_id, name = target, spam_strikes.sender_user(replied).full_name

        if action == "add":
            status = await trust(chat_id, user_id, added_by=admin.id, name=name)
            text = views.whitelist_add_text(status, user_id, name)
        else:
            text = views.whitelist_remove_text(await untrust(chat_id, user_id), user_id, name)
        await message.reply_text(text, parse_mode=ParseMode.HTML)
    except Exception as exc:
        notice = report_error(logger, "处理白名单命令时出错", exc)
        await message.reply_text(f"操作失败，请稍后再试。\n{notice}")
