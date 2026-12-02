"""垃圾信息过滤的展示：帮助菜单与按钮，以及由业务结果生成的回复与警告文案，包括白名单命令的回复。

只依赖 Telegram 的按钮类型和 `operations.spam_control`、`operations.spam_whitelist` 的结果类型，不碰数据库、不发消息；
发送与编辑由适配层（`spam_control.py`、`spam_whitelist.py`）负责。
"""

from __future__ import annotations

import html
from collections.abc import Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from fogmoe_telegram_bot.features.moderation import spam_strikes
from fogmoe_telegram_bot.features.moderation.spam_ai import operations as spam_ai_operations

from .operations import spam_whitelist as whitelist_rules
from .operations.spam_control import AddKeywordResult, AddKeywordStatus, DeleteKeywordResult
from .operations.spam_whitelist import AddStatus as WhitelistStatus
from .repositories.spam_keywords import SpamKeyword
from .repositories.spam_whitelist import WhitelistEntry

# 「查看更多功能」按钮的回调数据；注册的 pattern 是 `^spam_help$`。
CALLBACK_HELP = "spam_help"

HELP_TEXT = (
    "🛡️ <b>垃圾信息过滤功能使用说明</b> 🛡️\n\n"
    "<b>基本命令：</b>\n"
    "/spam - 开启/关闭垃圾信息过滤\n"
    "/spam help - 显示此帮助信息\n\n"
    "<b>过滤设置：</b>\n"
    "/spam links on - 开启链接过滤\n"
    "/spam links off - 关闭链接过滤\n"
    "/spam mentions on - 开启@提及过滤\n"
    "/spam mentions off - 关闭@提及过滤\n\n"
    "<b>自定义垃圾词：</b>\n"
    "/spam list - 列出自定义垃圾词\n"
    "/spam add &lt;关键词&gt; - 添加自定义垃圾词\n"
    "/spam add //&lt;正则表达式&gt; - 添加正则表达式匹配\n"
    "/spam del &lt;关键词&gt; - 删除自定义垃圾词\n\n"
    "<b>AI 识别（付费，可单独开启）：</b>\n"
    "/spam ai - 查看 AI 识别状态\n"
    "/spam ai on - 开启 AI 识别\n"
    "/spam ai off - 暂停 AI 识别\n"
    f"/spam ai renew - 续费 {spam_ai_operations.PERIOD_DAYS} 天\n\n"
    "<b>白名单：</b>\n"
    "/spam whitelist - 查看白名单\n"
    "/spam whitelist add &lt;用户ID&gt; - 加入白名单（也可以回复对方的消息发送）\n"
    "/spam whitelist del &lt;用户ID&gt; - 移出白名单（也可以回复对方的消息发送）\n\n"
    "<b>注意事项：</b>\n"
    "• 启用链接过滤后，所有包含链接的消息将被自动删除\n"
    "• 启用@提及过滤后，所有包含@用户名的消息将被自动删除\n"
    "• 每个群组最多可设置10个自定义垃圾词\n"
    "• 有自定义垃圾词时，全局垃圾词库将不生效\n"
    "• 管理员和白名单里的成员发送的消息不会被检测；"
    f"每个群组的白名单最多 {whitelist_rules.MAX_MEMBERS} 人\n"
    "• 消息被删后的警告下面有「加入白名单」按钮，误删时管理员可以一键把对方加入白名单\n"
    "• 图片和视频的说明文字、消息下面按钮上的文字和链接也会被检测\n"
    f"• {spam_strikes.WINDOW_TEXT}因自定义垃圾词或 AI 识别被删除 {spam_strikes.STRIKES_TO_KICK} 条消息的成员会被移出群组，"
    f"{spam_strikes.BAN_SECONDS // 3600} 小时内无法重新加入（需要机器人有封禁成员的权限）；全局垃圾词库命中只警告\n"
    f"• AI 识别每 {spam_ai_operations.PERIOD_DAYS} 天 {spam_ai_operations.PERIOD_PRICE} 金币，"
    "由开通或续费的管理员支付，到期不会自动扣费\n"
    f"• 开启 AI 识别后，每位成员接下来在本群发的 {spam_ai_operations.CHECKED_MESSAGES_PER_MEMBER} 条消息会由 AI 检查，"
    "被检查的消息会发送给第三方 AI 服务判断\n"
    "• AI 识别不需要打开 /spam 总开关；总开关关着时不检查链接、@提及和垃圾词，只用 AI 检查\n"
    "• 使用前请确保机器人有删除消息的权限"
)

# HTML 发送失败时的纯文本版本
HELP_TEXT_PLAIN = (
    "垃圾信息过滤功能命令说明：\n\n"
    "基本命令：\n"
    "/spam - 开启/关闭垃圾信息过滤\n"
    "/spam help - 显示此帮助信息\n\n"
    "过滤设置：\n"
    "/spam links on/off - 开启/关闭链接过滤\n"
    "/spam mentions on/off - 开启/关闭@提及过滤\n\n"
    "自定义垃圾词：\n"
    "/spam list - 列出自定义垃圾词\n"
    "/spam add <词> - 添加垃圾词\n"
    "/spam del <词> - 删除垃圾词\n\n"
    "AI 识别（付费，可单独开启）：\n"
    "/spam ai - 查看 AI 识别状态\n"
    "/spam ai on/off - 开启/暂停 AI 识别\n"
    f"/spam ai renew - 续费 {spam_ai_operations.PERIOD_DAYS} 天\n\n"
    "白名单（名单里的成员不检测）：\n"
    "/spam whitelist - 查看白名单\n"
    "/spam whitelist add/del <用户ID> - 加入/移出白名单（也可以回复对方的消息发送）\n"
)

LINKS_USAGE = "设置链接过滤的正确格式是：\n/spam links on - 开启链接过滤\n/spam links off - 关闭链接过滤"
MENTIONS_USAGE = (
    "设置@提及过滤的正确格式是：\n/spam mentions on - 开启@提及过滤\n/spam mentions off - 关闭@提及过滤"
)
ADD_USAGE = (
    "添加自定义垃圾词的正确格式是：\n"
    "/spam add <垃圾词>\n\n"
    "添加正则表达式格式：\n"
    "/spam add //正则表达式\n\n"
    "示例：\n"
    "/spam add 博彩\n"
    "/spam add //\\d+元.*充值"
)
DEL_USAGE = "删除自定义垃圾词的正确格式是：\n/spam del <垃圾词>"
BAD_OPTION = "参数错误。请使用 on 或 off。"

# 白名单：纯文本
WHITELIST_USAGE = (
    "白名单里的成员和管理员一样，发的消息不经过垃圾信息过滤（链接、@提及、垃圾词和 AI 识别都不检查）。\n\n"
    "/spam whitelist - 查看白名单\n"
    "/spam whitelist add - 回复一条消息发送，把发送者加入白名单\n"
    "/spam whitelist add <用户ID> - 按用户 ID 加入白名单\n"
    "/spam whitelist del - 回复一条消息发送，把发送者移出白名单\n"
    "/spam whitelist del <用户ID> - 按用户 ID 移出白名单"
)
WHITELIST_BAD_ID = "用户 ID 是一串数字，可以在 /spam whitelist 的列表里找到；也可以直接回复对方的消息发送命令。"
WHITELIST_NOT_PERSON = (
    "这条消息不是成员以个人身份发的（频道、匿名管理员或机器人），白名单只记个人。"
    "请回复对方本人发的消息，或者写用户 ID。"
)
WHITELIST_BOT = "这是机器人账号，不需要加入白名单：机器人发的消息本来就不检测，访客 bot 的回复按 @ 它的成员算。"
WHITELIST_FULL = (
    f"白名单最多 {whitelist_rules.MAX_MEMBERS} 人，已经满了。请先用 /spam whitelist del 移出一些。"
)
# 白名单列表里的名字最多显示这么多个字
WHITELIST_NAME_CHARS = 32

# Markdown
ENABLED_TEXT = "垃圾信息过滤功能已 ***开启***。我将自动删除可能的垃圾消息并发出警告。"
DISABLED_TEXT = "垃圾信息过滤功能已 ***关闭***。"


def disabled_text(ai_running: bool) -> str:
    """关掉总开关之后的回复；单独开着的 AI 识别不受影响，提醒一句。"""
    if not ai_running:
        return DISABLED_TEXT
    return f"{DISABLED_TEXT}\nAI 识别不受影响，仍在运行；如需暂停，使用 /spam ai off。"


def help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("查看更多功能 (管理员)", callback_data=CALLBACK_HELP)]])


def link_blocking_text(enabled: bool) -> str:
    status = "开启" if enabled else "关闭"
    return f"链接过滤功能已{status}。{'所有链接消息将被视为垃圾信息处理。' if enabled else ''}"


def mention_blocking_text(enabled: bool) -> str:
    status = "开启" if enabled else "关闭"
    return f"@mention过滤功能已{status}。{'所有包含@mention的消息将被自动删除。' if enabled else ''}"


_ADD_KEYWORD_TEXT = {
    AddKeywordStatus.ADDED: "已添加自定义垃圾词: '{keyword}'",
    AddKeywordStatus.UPDATED: "已更新自定义垃圾词: '{keyword}'",
    AddKeywordStatus.INVALID_REGEX: "无效的正则表达式: {keyword}",
    AddKeywordStatus.TOO_LONG: "垃圾词太长，请不要超过255个字符。",
    AddKeywordStatus.LIMIT_REACHED: "每个群组最多只能设置10个自定义垃圾词，请先删除一些再添加。",
}


def add_keyword_text(result: AddKeywordResult) -> str:
    return _ADD_KEYWORD_TEXT[result.status].format(keyword=result.keyword)


def delete_keyword_text(result: DeleteKeywordResult) -> str:
    if result.deleted:
        return f"已删除自定义垃圾词: '{result.keyword}'"
    return f"未找到自定义垃圾词: '{result.keyword}'"


def keyword_list_text(keywords: list[SpamKeyword]) -> str:
    if not keywords:
        return "当前群组没有设置任何自定义垃圾词。"
    lines = ["当前群组的自定义垃圾词列表：\n"]
    for idx, keyword in enumerate(keywords, 1):
        if keyword.is_regex:
            lines.append(f"{idx}. 正则: '//{keyword.keyword}'")
        else:
            lines.append(f"{idx}. 关键词: '{keyword.keyword}'")
    lines.append("\n使用 /spam add <垃圾词> 添加垃圾词")
    lines.append("使用 /spam del <垃圾词> 删除垃圾词")
    return "\n".join(lines)


def whitelist_member_html(user_id: int, name: str | None) -> str:
    """白名单里提到成员的写法：名字（加入时记下的）和点按就能复制的用户 ID。
    不用提及链接，免得列表一发出去，名单里的人都被提醒一遍。"""
    code = f"<code>{int(user_id)}</code>"
    if not name:
        return code
    if len(name) > WHITELIST_NAME_CHARS:
        name = name[: WHITELIST_NAME_CHARS - 1] + "…"
    return f"{html.escape(name)}（{code}）"


def whitelist_text(entries: Sequence[WhitelistEntry]) -> str:
    """`/spam whitelist` 的回复（HTML）。"""
    if not entries:
        return f"本群的白名单是空的。\n\n{html.escape(WHITELIST_USAGE)}"
    lines = [f"本群的白名单（{len(entries)}/{whitelist_rules.MAX_MEMBERS} 人），这些成员发的消息不经过垃圾信息过滤：\n"]
    lines += [
        f"{index}. {whitelist_member_html(entry.user_id, entry.user_name)}" for index, entry in enumerate(entries, 1)
    ]
    lines.append(html.escape("\n移出白名单：/spam whitelist del <用户ID>，或者回复对方的消息发送 /spam whitelist del"))
    return "\n".join(lines)


def whitelist_add_text(status: WhitelistStatus, user_id: int, name: str | None) -> str:
    """`/spam whitelist add` 的回复（HTML）。"""
    who = whitelist_member_html(user_id, name)
    if status is WhitelistStatus.ADDED:
        return f"已将 {who} 加入白名单，之后不再检测对方的消息。"
    if status is WhitelistStatus.ALREADY_LISTED:
        return f"{who} 已经在白名单里了。"
    return html.escape(WHITELIST_FULL)


def whitelist_remove_text(removed: bool, user_id: int, name: str | None) -> str:
    """`/spam whitelist del` 的回复（HTML）。"""
    who = whitelist_member_html(user_id, name)
    if removed:
        return f"已将 {who} 移出白名单，之后照常检测。"
    return f"{who} 不在白名单里。"


def link_warning(sender_html: str, link: str, count: int) -> str:
    return (
        f"⚠️ 注意: {sender_html} 发送的消息包含链接 <tg-spoiler>{html.escape(link)}</tg-spoiler>，已被自动删除。\n"
        f"本群组禁止发送链接。这是第 {count} 次警告。"
    )


def mention_warning(sender_html: str, mention: str, count: int) -> str:
    return (
        f"⚠️ 注意: {sender_html} 发送的消息包含@提及 <tg-spoiler>{mention}</tg-spoiler>，已被自动删除。\n"
        f"本群组禁止@提及用户。这是第 {count} 次警告。"
    )


def spam_reason_html(word: str) -> str:
    """接在发送者后面的删除原因。"""
    return f"发送的消息包含垃圾内容 <tg-spoiler>{html.escape(word)}</tg-spoiler>"


def global_word_warning(sender_html: str, reason_html: str, count: int) -> str:
    return (
        f"⚠️ 注意: {sender_html} {reason_html}，已被自动删除。\n"
        f"这是第 {count} 次警告。持续发送垃圾信息可能导致被禁言或移出群组。"
    )
