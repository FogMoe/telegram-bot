"""垃圾信息过滤的白名单（真实 MySQL）：每个群单独记、同一个人只记一次、人数上限、移出，以及并发重复加入不影响同一事务。"""

import pytest
from mysql_support import fetch, fetch_scalar, run

from fogmoe_telegram_bot.core import sql
from fogmoe_telegram_bot.features.moderation.operations import spam_whitelist as rules
from fogmoe_telegram_bot.features.moderation.operations.spam_whitelist import AddStatus
from fogmoe_telegram_bot.features.moderation.repositories import spam_whitelist as repository

CHAT = -1001


@pytest.fixture(autouse=True)
def _fresh_cache():
    rules._cache.clear()
    yield
    rules._cache.clear()


def add(user_id, name="小美", chat_id=CHAT, added_by=1):
    return run(rules.add_member(chat_id, user_id, user_name=name, added_by=added_by))


def test_members_are_listed_once_per_group_in_the_order_they_joined(app_database):
    assert add(7) is AddStatus.ADDED
    assert add(8, name=None, added_by=2) is AddStatus.ADDED
    assert add(7, name="改了名字") is AddStatus.ALREADY_LISTED
    assert add(7, chat_id=-1002) is AddStatus.ADDED  # 别的群单独记

    entries = run(rules.list_members(CHAT))

    assert [(entry.user_id, entry.user_name, entry.added_by) for entry in entries] == [(7, "小美", 1), (8, None, 2)]
    assert run(rules.is_whitelisted(CHAT, 7)) and run(rules.is_whitelisted(CHAT, 8))
    assert not run(rules.is_whitelisted(CHAT, 9))
    assert fetch_scalar(
        app_database, "SELECT TIMESTAMPDIFF(MINUTE, created_at, UTC_TIMESTAMP(6)) FROM group_spam_whitelist LIMIT 1"
    ) in (0, 1)


def test_a_full_list_takes_no_one_new(app_database, monkeypatch):
    monkeypatch.setattr(rules, "MAX_MEMBERS", 2)
    add(7)
    add(8)

    assert add(9) is AddStatus.LIMIT_REACHED
    assert add(8) is AddStatus.ALREADY_LISTED
    assert add(9, chat_id=-1002) is AddStatus.ADDED  # 上限按群算
    assert fetch_scalar(app_database, "SELECT COUNT(*) FROM group_spam_whitelist WHERE chat_id = %s", (CHAT,)) == 2


def test_removing_takes_effect_on_the_message_path_at_once(app_database):
    add(7)
    assert run(rules.is_whitelisted(CHAT, 7))

    assert run(rules.remove_member(CHAT, 7)) is True
    assert run(rules.remove_member(CHAT, 7)) is False
    assert not run(rules.is_whitelisted(CHAT, 7))


def test_a_duplicate_insert_leaves_the_rest_of_the_transaction_intact(app_database):
    # 另一位管理员同时加了同一个人：重复的 INSERT 返回 False，同一个事务里的其他写入照常提交
    async def scenario():
        async with sql.transaction() as connection:
            first = await repository.add_entry(connection, CHAT, 7, user_name=None, added_by=1)
            again = await repository.add_entry(connection, CHAT, 7, user_name="小美", added_by=2)
            other = await repository.add_entry(connection, CHAT, 8, user_name=None, added_by=2)
        return first, again, other

    assert run(scenario()) == (True, False, True)
    assert fetch(app_database, "SELECT user_id, user_name, added_by FROM group_spam_whitelist ORDER BY user_id") == [
        {"user_id": 7, "user_name": None, "added_by": 1},
        {"user_id": 8, "user_name": None, "added_by": 2},
    ]
