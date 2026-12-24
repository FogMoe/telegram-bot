"""垃圾信息过滤的白名单：人数上限与缓存、列表与回复文案、`/spam whitelist` 命令（不连网络、不连数据库）。

警告上的「加入白名单」按钮在 test_admin_ban.py，消息过滤跳过白名单成员在 test_spam_ai.py。
"""

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from fogmoe_telegram_bot.features.moderation import spam_control, spam_strikes, spam_whitelist
from fogmoe_telegram_bot.features.moderation import spam_control_views as views
from fogmoe_telegram_bot.features.moderation.operations import spam_whitelist as rules
from fogmoe_telegram_bot.features.moderation.operations.spam_whitelist import AddStatus
from fogmoe_telegram_bot.features.moderation.repositories import spam_whitelist as repository
from fogmoe_telegram_bot.features.moderation.repositories.spam_whitelist import WhitelistEntry

CHAT_ID = -100
ADMIN_ID = 1


class Recorder:
    def __init__(self, result=None, errors=()):
        self.calls = []
        self._result = result
        self._errors = list(errors)

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self._errors:
            error = self._errors.pop(0)
            if error is not None:
                raise error
        return self._result


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(spam_strikes, "TRACKER", spam_strikes.StrikeTracker(spam_strikes.STRIKE_WINDOW_SECONDS))
    rules._cache.clear()
    yield
    rules._cache.clear()


@asynccontextmanager
async def fake_transaction():
    yield "conn"


class Repository:
    """打桩一次写入：名单里是否已有这个人、现在有几个人，记录写入。"""

    def __init__(self, monkeypatch, *, listed=False, count=0, inserted=True, removed=True):
        self.adds = Recorder(result=inserted)
        self.removes = Recorder(result=removed)

        async def contains(chat_id, user_id, *, connection=None):
            return listed

        async def count_entries(chat_id, *, connection=None):
            return count

        monkeypatch.setattr(rules.sql, "transaction", fake_transaction)
        monkeypatch.setattr(repository, "contains", contains)
        monkeypatch.setattr(repository, "count_entries", count_entries)
        monkeypatch.setattr(repository, "add_entry", self.adds)
        monkeypatch.setattr(repository, "remove_entry", self.removes)


def add(user_id=7, name="小美"):
    return asyncio.run(rules.add_member(CHAT_ID, user_id, user_name=name, added_by=ADMIN_ID))


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------


def test_adding_records_the_member_and_who_added_them(monkeypatch):
    repo = Repository(monkeypatch, count=3)

    assert add() is AddStatus.ADDED
    assert repo.adds.calls == [(("conn", CHAT_ID, 7), {"user_name": "小美", "added_by": ADMIN_ID})]


def test_a_full_list_takes_no_one_new(monkeypatch):
    repo = Repository(monkeypatch, count=rules.MAX_MEMBERS)

    assert add() is AddStatus.LIMIT_REACHED
    assert repo.adds.calls == []


def test_someone_already_listed_is_not_added_again_even_when_the_list_is_full(monkeypatch):
    repo = Repository(monkeypatch, listed=True, count=rules.MAX_MEMBERS)

    assert add() is AddStatus.ALREADY_LISTED
    assert repo.adds.calls == []


def test_a_concurrent_add_of_the_same_member_counts_as_already_listed(monkeypatch):
    Repository(monkeypatch, inserted=False)

    assert add() is AddStatus.ALREADY_LISTED


@pytest.mark.parametrize(
    ("name", "stored"),
    [("  小美  ", "小美"), ("   ", None), (None, None), ("名" * 300, "名" * rules.MAX_NAME_LENGTH)],
    ids=["padded", "blank", "missing", "too-long"],
)
def test_names_are_trimmed_and_blank_ones_dropped(monkeypatch, name, stored):
    repo = Repository(monkeypatch)

    add(name=name)

    assert repo.adds.calls[0][1]["user_name"] == stored


def test_removing_reports_whether_the_member_was_listed(monkeypatch):
    repo = Repository(monkeypatch, removed=False)

    assert asyncio.run(rules.remove_member(CHAT_ID, 7)) is False
    assert repo.removes.calls == [(("conn", CHAT_ID, 7), {})]


# ---------------------------------------------------------------------------
# 消息路径上的缓存
# ---------------------------------------------------------------------------


def stub_reads(monkeypatch, result=(7,), errors=()):
    reads = Recorder(result=list(result), errors=errors)
    monkeypatch.setattr(repository, "list_user_ids", reads)
    return reads


def is_whitelisted(user_id=7):
    return asyncio.run(rules.is_whitelisted(CHAT_ID, user_id))


def test_the_list_is_read_once_per_cache_period(monkeypatch):
    reads = stub_reads(monkeypatch)

    assert is_whitelisted(7) and not is_whitelisted(8)
    assert len(reads.calls) == 1

    rules._cache[CHAT_ID] = (time.monotonic() - rules.CACHE_SECONDS - 1, frozenset())
    assert is_whitelisted(7)
    assert len(reads.calls) == 2


@pytest.mark.parametrize("change", ["add", "remove"])
def test_changes_in_this_process_take_effect_at_once(monkeypatch, change):
    Repository(monkeypatch)
    reads = stub_reads(monkeypatch)
    is_whitelisted()

    if change == "add":
        add(user_id=8)
    else:
        asyncio.run(rules.remove_member(CHAT_ID, 7))
    is_whitelisted()

    assert len(reads.calls) == 2


def test_a_read_that_overlaps_a_change_is_not_cached(monkeypatch):
    # 消息路径上的读取拿到旧名单之后、写进缓存之前，管理员加了人：旧名单不能留在缓存里
    Repository(monkeypatch)
    reads = []
    release = asyncio.Event()

    async def list_user_ids(chat_id, *, connection=None):
        reads.append(chat_id)
        if len(reads) == 1:
            await release.wait()
            return [7]  # 改之前的名单
        return [7, 8]

    monkeypatch.setattr(repository, "list_user_ids", list_user_ids)

    async def scenario():
        in_flight = asyncio.create_task(rules.is_whitelisted(CHAT_ID, 8))
        await asyncio.sleep(0)  # 读取已经开始
        await rules.add_member(CHAT_ID, 8, user_name=None, added_by=ADMIN_ID)
        release.set()
        return await in_flight, await rules.is_whitelisted(CHAT_ID, 8)

    overlapping, next_message = asyncio.run(scenario())

    assert overlapping is False  # 和修改同时到达的那条消息按旧名单算
    assert next_message is True
    assert len(reads) == 2


def test_a_failed_read_keeps_the_old_list_and_retries_on_the_next_message(monkeypatch):
    reads = stub_reads(monkeypatch, errors=[RuntimeError("db down"), RuntimeError("db down")])
    rules._cache[CHAT_ID] = (time.monotonic() - rules.CACHE_SECONDS - 1, frozenset({7}))

    assert is_whitelisted(7)
    assert is_whitelisted(7)
    assert len(reads.calls) == 2


def test_a_failed_read_without_an_old_list_filters_as_usual(monkeypatch):
    stub_reads(monkeypatch, errors=[RuntimeError("db down")])

    assert not is_whitelisted(7)
    assert rules._cache == {}


# ---------------------------------------------------------------------------
# 文案
# ---------------------------------------------------------------------------


def entry(user_id, name):
    return WhitelistEntry(user_id, name, ADMIN_ID, datetime(2026, 12, 1))


def test_the_list_shows_names_and_copyable_ids_without_pinging_anyone():
    text = views.whitelist_text([entry(7, "小美 <b>"), entry(8, None), entry(9, "长" * 40)])

    lines = text.split("\n")
    assert lines[0] == f"本群的白名单（3/{rules.MAX_MEMBERS} 人），这些成员发的消息不经过垃圾信息过滤："
    assert lines[2:5] == [
        "1. 小美 &lt;b&gt;（<code>7</code>）",
        "2. <code>8</code>",
        f"3. {'长' * (views.WHITELIST_NAME_CHARS - 1)}…（<code>9</code>）",
    ]
    assert "/spam whitelist del &lt;用户ID&gt;" in text
    assert "tg://user" not in text


def test_an_empty_list_explains_how_to_add_members():
    text = views.whitelist_text([])

    assert text.startswith("本群的白名单是空的。")
    assert "/spam whitelist add &lt;用户ID&gt;" in text


@pytest.mark.parametrize(
    ("status", "reply"),
    [
        (AddStatus.ADDED, "已将 小美（<code>7</code>） 加入白名单，之后不再检测对方的消息。"),
        (AddStatus.ALREADY_LISTED, "小美（<code>7</code>） 已经在白名单里了。"),
        (AddStatus.LIMIT_REACHED, views.WHITELIST_FULL),
    ],
)
def test_add_replies(status, reply):
    assert views.whitelist_add_text(status, 7, "小美") == reply


def test_remove_replies():
    assert views.whitelist_remove_text(True, 7, None) == "已将 <code>7</code> 移出白名单，之后照常检测。"
    assert views.whitelist_remove_text(False, 7, None) == "<code>7</code> 不在白名单里。"


# ---------------------------------------------------------------------------
# /spam whitelist
# ---------------------------------------------------------------------------


def member_message(*, user_id=7, is_bot=False, sender_chat=None, forum_topic_created=None):
    user = SimpleNamespace(id=user_id, is_bot=is_bot, full_name="小美")
    return SimpleNamespace(
        chat_id=CHAT_ID,
        from_user=user,
        sender_chat=sender_chat,
        guest_bot_caller_user=None,
        guest_bot_caller_chat=None,
        forum_topic_created=forum_topic_created,
    )


class FakeBot:
    def __init__(self, name="小美", lookup_error=None, is_bot=False):
        self.name = name
        self.lookup_error = lookup_error
        self.is_bot = is_bot
        self.lookups = []

    async def get_chat_member(self, chat_id, user_id):
        self.lookups.append((chat_id, user_id))
        if self.lookup_error:
            raise self.lookup_error
        user = SimpleNamespace(id=user_id, full_name=self.name, is_bot=self.is_bot)
        return SimpleNamespace(status="member", user=user)


def run_command(*args, reply_to=None, bot=None, edited=False):
    message = SimpleNamespace(message_id=11, reply_text=Recorder(), reply_to_message=reply_to)
    update = SimpleNamespace(
        message=None if edited else message,
        effective_user=SimpleNamespace(id=ADMIN_ID),
        effective_chat=SimpleNamespace(id=CHAT_ID, type="supergroup"),
    )
    context = SimpleNamespace(bot=bot or FakeBot())
    asyncio.run(spam_whitelist.whitelist_command(update, context, list(args)))
    return message.reply_text.calls


def stub_operations(monkeypatch, *, add=AddStatus.ADDED, removed=True, entries=(), error=None):
    calls = SimpleNamespace(
        adds=Recorder(result=add, errors=[error]),
        removes=Recorder(result=removed, errors=[error]),
        lists=Recorder(result=list(entries), errors=[error]),
    )
    monkeypatch.setattr(rules, "add_member", calls.adds)
    monkeypatch.setattr(rules, "remove_member", calls.removes)
    monkeypatch.setattr(rules, "list_members", calls.lists)
    return calls


@pytest.mark.parametrize("args", [(), ("list",), ("LIST",)])
def test_the_command_lists_the_whitelist(monkeypatch, args):
    calls = stub_operations(monkeypatch, entries=[entry(7, "小美")])

    replies = run_command(*args)

    assert calls.lists.calls == [((CHAT_ID,), {})]
    assert replies == [((views.whitelist_text([entry(7, "小美")]),), {"parse_mode": ParseMode.HTML})]


def test_adding_by_replying_to_a_member_clears_their_strikes(monkeypatch):
    calls = stub_operations(monkeypatch)
    spam_strikes.TRACKER.record(CHAT_ID, 7)
    bot = FakeBot()

    replies = run_command("add", reply_to=member_message(), bot=bot)

    assert calls.adds.calls == [((CHAT_ID, 7), {"user_name": "小美", "added_by": ADMIN_ID})]
    assert bot.lookups == []  # 名字就在被回复的消息上
    assert replies == [((views.whitelist_add_text(AddStatus.ADDED, 7, "小美"),), {"parse_mode": ParseMode.HTML})]
    assert spam_strikes.TRACKER.record(CHAT_ID, 7) == 1


@pytest.mark.parametrize(("bot", "name"), [(FakeBot(name="阿明"), "阿明"), (FakeBot(lookup_error=BadRequest("User not found")), None)])
def test_adding_by_id_looks_up_the_name_when_it_can(monkeypatch, bot, name):
    calls = stub_operations(monkeypatch)

    replies = run_command("add", "123456789", bot=bot)

    assert bot.lookups == [(CHAT_ID, 123456789)]
    assert calls.adds.calls == [((CHAT_ID, 123456789), {"user_name": name, "added_by": ADMIN_ID})]
    assert replies[0][0][0] == views.whitelist_add_text(AddStatus.ADDED, 123456789, name)


def test_bots_are_refused_by_id_but_can_still_be_removed(monkeypatch):
    # 机器人永远对不上白名单，加进去只会白占名额；以前存进去的照样能按 ID 删掉
    calls = stub_operations(monkeypatch)
    bot = FakeBot(name="Utility Bot", is_bot=True)

    added = run_command("add", "900", bot=bot)
    removed = run_command("del", "900", bot=bot)

    assert added == [((views.WHITELIST_BOT,), {})]
    assert calls.adds.calls == []
    assert calls.removes.calls == [((CHAT_ID, 900), {})]
    assert "已将" in removed[0][0][0]


def test_a_full_list_keeps_the_strikes(monkeypatch):
    stub_operations(monkeypatch, add=AddStatus.LIMIT_REACHED)
    spam_strikes.TRACKER.record(CHAT_ID, 7)

    replies = run_command("add", "7")

    assert replies[0][0][0] == views.WHITELIST_FULL
    assert spam_strikes.TRACKER.record(CHAT_ID, 7) == 2


@pytest.mark.parametrize(("removed", "reply"), [(True, "已将"), (False, "不在白名单里")])
def test_removing_by_id_or_by_reply(monkeypatch, removed, reply):
    calls = stub_operations(monkeypatch, removed=removed)
    bot = FakeBot()

    by_id = run_command("del", "7", bot=bot)
    by_reply = run_command("del", reply_to=member_message())

    assert calls.removes.calls == [((CHAT_ID, 7), {}), ((CHAT_ID, 7), {})]
    assert bot.lookups == []  # 移出不需要名字
    assert reply in by_id[0][0][0] and reply in by_reply[0][0][0]


@pytest.mark.parametrize(
    "reply_to",
    [
        member_message(sender_chat=SimpleNamespace(id=-1009, title="某频道")),
        member_message(user_id=900, is_bot=True),
    ],
    ids=["as-channel", "bot"],
)
def test_only_people_speaking_as_themselves_can_be_whitelisted(monkeypatch, reply_to):
    calls = stub_operations(monkeypatch)

    replies = run_command("add", reply_to=reply_to)

    assert replies == [((views.WHITELIST_NOT_PERSON,), {})]
    assert calls.adds.calls == []


def test_the_first_message_of_a_forum_topic_is_not_a_reply(monkeypatch):
    # 论坛话题里没回复任何消息时，Telegram 把建话题的服务消息当作被回复的消息：不能把建话题的人加进白名单
    calls = stub_operations(monkeypatch)

    replies = run_command("add", reply_to=member_message(forum_topic_created=SimpleNamespace(name="闲聊")))

    assert replies == [((views.WHITELIST_USAGE,), {})]
    assert calls.adds.calls == []


@pytest.mark.parametrize("raw", ["abc", "-1001234", "0", "1e5", "@xiaomei", str(2**52)])
def test_ids_that_are_not_a_persons_are_refused(monkeypatch, raw):
    calls = stub_operations(monkeypatch)

    replies = run_command("add", raw)

    assert replies == [((views.WHITELIST_BAD_ID,), {})]
    assert calls.adds.calls == []


@pytest.mark.parametrize("args", [("add",), ("del",), ("remove", "7")])
def test_missing_targets_and_unknown_actions_show_the_usage(monkeypatch, args):
    calls = stub_operations(monkeypatch)

    replies = run_command(*args)

    assert replies == [((views.WHITELIST_USAGE,), {})]
    assert calls.adds.calls == [] and calls.removes.calls == []


def test_an_edited_command_is_not_run_again(monkeypatch):
    calls = stub_operations(monkeypatch)

    run_command("add", "7", edited=True)

    assert calls.adds.calls == []


def test_a_database_error_is_reported_without_details(monkeypatch):
    stub_operations(monkeypatch, error=RuntimeError("db password=hunter2"))

    replies = run_command()

    (text,), _ = replies[0]
    assert text.startswith("操作失败，请稍后再试。") and "hunter2" not in text


def test_spam_whitelist_is_a_subcommand_for_admins(monkeypatch):
    seen = []

    async def whitelist_command(update, context, args):
        seen.append(args)

    monkeypatch.setattr(spam_whitelist, "whitelist_command", whitelist_command)
    update = SimpleNamespace(
        message=SimpleNamespace(reply_text=Recorder()),
        effective_chat=SimpleNamespace(id=CHAT_ID, type="supergroup"),
        effective_user=SimpleNamespace(id=ADMIN_ID),
    )
    member = SimpleNamespace(status="administrator")
    context = SimpleNamespace(args=["whitelist", "add", "7"], bot=SimpleNamespace(get_chat_member=Recorder(result=member)))

    asyncio.run(spam_control.toggle_spam_control.__wrapped__(update, context))

    assert seen == [["add", "7"]]
