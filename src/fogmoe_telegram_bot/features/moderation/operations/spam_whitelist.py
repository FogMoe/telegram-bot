"""垃圾信息过滤的白名单：名单里的成员和管理员一样，发的消息不经过过滤（链接、@提及、垃圾词与 AI 识别）。不依赖 Telegram。

规则：

- 名单按群记，只记个人；以频道或群的身份发的消息、机器人自己发的消息没有对应的个人，不适用。
- 每个群最多 `MAX_MEMBERS` 人。已经在名单里的人再加一次不算新加入，不受人数上限影响。
- 名单只管自动过滤，不影响 /report 举报。

消息路径上每条消息都要问一次，所以每个群的名单在进程内存里缓存 `CACHE_SECONDS` 秒，本进程里的修改立即作废缓存。
读的时候正好有修改提交的，读到的可能是改之前的名单，不写进缓存，下一条消息再读。
读取失败时沿用缓存里的旧名单，没有旧名单就当作空名单照常过滤；失败不写缓存，下一条消息再读。
"""

from __future__ import annotations

import logging
import time
from enum import StrEnum

from fogmoe_telegram_bot.core import sql
from fogmoe_telegram_bot.core.redaction import log_exception

from ..repositories import spam_whitelist
from ..repositories.spam_whitelist import WhitelistEntry

logger = logging.getLogger(__name__)

MAX_MEMBERS = 50
CACHE_SECONDS = 300
# `user_name` 列宽；Telegram 的名字最多 129 个字符，这里只是兜底
MAX_NAME_LENGTH = 255


class AddStatus(StrEnum):
    ADDED = "added"
    ALREADY_LISTED = "already_listed"
    LIMIT_REACHED = "limit_reached"


def _clean_name(name: str | None) -> str | None:
    name = (name or "").strip()
    return name[:MAX_NAME_LENGTH] or None


async def add_member(chat_id: int, user_id: int, *, user_name: str | None, added_by: int) -> AddStatus:
    """把成员加入白名单，`user_name` 是列表里显示的名字（可以没有）。数据库出错时抛出。"""
    async with sql.transaction() as connection:
        if await spam_whitelist.contains(chat_id, user_id, connection=connection):
            return AddStatus.ALREADY_LISTED
        if await spam_whitelist.count_entries(chat_id, connection=connection) >= MAX_MEMBERS:
            return AddStatus.LIMIT_REACHED
        added = await spam_whitelist.add_entry(
            connection, chat_id, user_id, user_name=_clean_name(user_name), added_by=added_by
        )
    forget(chat_id)
    # 另一位管理员同时加了同一个人
    return AddStatus.ADDED if added else AddStatus.ALREADY_LISTED


async def remove_member(chat_id: int, user_id: int) -> bool:
    """移出白名单；本来就不在名单里时返回 False。数据库出错时抛出。"""
    async with sql.transaction() as connection:
        removed = await spam_whitelist.remove_entry(connection, chat_id, user_id)
    forget(chat_id)
    return removed


async def list_members(chat_id: int) -> list[WhitelistEntry]:
    """群里的白名单，先加入的在前（直接读数据库，不走缓存）。"""
    return await spam_whitelist.list_entries(chat_id)


# ---------------------------------------------------------------------------
# 消息路径
# ---------------------------------------------------------------------------

# {chat_id: (读取时刻, 名单里的用户 id)}
_cache: dict[int, tuple[float, frozenset[int]]] = {}
# 本进程提交过几次修改。修改很少，不分群：读的过程中任何群改过名单，这次读到的都不进缓存
_writes = 0


def forget(chat_id: int) -> None:
    global _writes
    _writes += 1
    _cache.pop(chat_id, None)


async def _whitelisted_ids(chat_id: int) -> frozenset[int]:
    now = time.monotonic()
    cached = _cache.get(chat_id)
    if cached is not None and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    writes_before = _writes
    try:
        user_ids = frozenset(await spam_whitelist.list_user_ids(chat_id))
    except Exception as exc:
        log_exception(logger, f"读取群 {chat_id} 的白名单失败", exc, include_traceback=False)
        return cached[1] if cached is not None else frozenset()
    if _writes == writes_before:
        _cache[chat_id] = (now, user_ids)
    return user_ids


async def is_whitelisted(chat_id: int, user_id: int) -> bool:
    """成员在不在本群的白名单里；读不到名单时按缓存里的旧名单或空名单回答，不抛出。"""
    return user_id in await _whitelisted_ids(chat_id)
