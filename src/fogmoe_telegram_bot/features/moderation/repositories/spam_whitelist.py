"""群的垃圾信息过滤白名单（`group_spam_whitelist`，迁移 0024）：名单里的成员发的消息不经过过滤。

人数上限与消息路径上的缓存在 `features/moderation/operations/spam_whitelist.py`；这里是单条语句级别的读写。
时间是 UTC，数据库里是不带时区的 DATETIME(6)，读出来是 naive datetime。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from fogmoe_telegram_bot.core import sql


@dataclass(frozen=True, slots=True)
class WhitelistEntry:
    user_id: int
    user_name: str | None  # 加入时的名字，读不到时为 None
    added_by: int
    created_at: datetime  # UTC，naive


async def list_entries(chat_id: int, *, connection: AsyncConnection | None = None) -> list[WhitelistEntry]:
    """群里的白名单，先加入的在前。"""
    rows = await sql.fetch_all(
        "SELECT user_id, user_name, added_by, created_at FROM group_spam_whitelist "
        "WHERE chat_id = %s ORDER BY created_at, user_id",
        (chat_id,),
        connection=connection,
    )
    return [
        WhitelistEntry(int(row[0]), None if row[1] is None else str(row[1]), int(row[2]), row[3])
        for row in rows
    ]


async def list_user_ids(chat_id: int, *, connection: AsyncConnection | None = None) -> list[int]:
    rows = await sql.fetch_all(
        "SELECT user_id FROM group_spam_whitelist WHERE chat_id = %s",
        (chat_id,),
        connection=connection,
    )
    return [int(row[0]) for row in rows]


async def contains(chat_id: int, user_id: int, *, connection: AsyncConnection | None = None) -> bool:
    row = await sql.fetch_one(
        "SELECT user_id FROM group_spam_whitelist WHERE chat_id = %s AND user_id = %s",
        (chat_id, user_id),
        connection=connection,
    )
    return row is not None


async def count_entries(chat_id: int, *, connection: AsyncConnection | None = None) -> int:
    row = await sql.fetch_one(
        "SELECT COUNT(*) FROM group_spam_whitelist WHERE chat_id = %s",
        (chat_id,),
        connection=connection,
    )
    return int(row[0]) if row else 0


async def add_entry(
    connection: AsyncConnection, chat_id: int, user_id: int, *, user_name: str | None, added_by: int
) -> bool:
    """加入白名单；已经在名单里时不改动，返回 False。"""
    try:
        await connection.exec_driver_sql(
            "INSERT INTO group_spam_whitelist (chat_id, user_id, user_name, added_by, created_at) "
            "VALUES (%s, %s, %s, %s, UTC_TIMESTAMP(6))",
            (chat_id, user_id, user_name, added_by),
        )
    except IntegrityError as exc:
        if sql.is_duplicate_key_error(exc):
            return False
        raise
    return True


async def remove_entry(connection: AsyncConnection, chat_id: int, user_id: int) -> bool:
    """移出白名单；本来就不在名单里时返回 False。"""
    result = await connection.exec_driver_sql(
        "DELETE FROM group_spam_whitelist WHERE chat_id = %s AND user_id = %s",
        (chat_id, user_id),
    )
    return result.rowcount > 0
