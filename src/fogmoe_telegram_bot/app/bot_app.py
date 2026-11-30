import asyncio
import contextvars
import logging
from typing import Any

from telegram import Update
from telegram.ext import Application, ApplicationBuilder, Job, JobQueue
from telegram.request import HTTPXRequest

from fogmoe_telegram_bot.core import config
from fogmoe_telegram_bot.core.telegram_history import HistoryTrackingExtBot
from fogmoe_telegram_bot.features.conversation.lifecycle import post_init

from . import runtime_lifecycle
from .handler_registry import register_handlers

# 与 Telegram 的默认一致（不收 chat_member 和两种 reaction），但显式列出：不传时 Telegram 沿用上次
# 设置过的列表，那份列表可能没有 guest_message 这类新类型。
ALLOWED_UPDATES = [
    update_type
    for update_type in Update.ALL_TYPES
    if update_type
    not in (Update.CHAT_MEMBER, Update.MESSAGE_REACTION, Update.MESSAGE_REACTION_COUNT)
]


class BotApplication(Application):  # type: ignore[type-arg]
    """在 PTB 开始停止的第一刻通知运行时：关闭准入、给在途轮次宽限。

    PTB 的 `stop()` 会等所有在途的 handler 结束才进入 `post_stop`；不提前通知的话，
    排队中的对话会白白等到自己的截止时间。顺序见 `runtime_lifecycle`。
    """

    __slots__ = ()

    async def stop(self) -> None:
        runtime_lifecycle.begin_shutdown()
        await super().stop()


class FreshContextJobQueue(JobQueue):  # type: ignore[type-arg]
    """每个 job 都在全新的 `contextvars` 上下文里运行。

    APScheduler 在 `run_once` 这类调用唤醒调度器时拷贝当时的 contextvars，之后整条定时器链上的 job 都跑在
    这份拷贝里：某个 handler 排了一个 job，之后所有 job（包括启动时挂上的周期任务）都带着那个 update 的
    历史来源，job 在同一个群里发出、改写的消息（验证超时、X 同步推文等）就会记进那个人的个人历史。
    job 不属于任何 update，从空上下文开始。
    """

    @staticmethod
    async def job_callback(job_queue: "JobQueue[Any]", job: "Job[Any]") -> None:
        await asyncio.get_running_loop().create_task(
            JobQueue.job_callback(job_queue, job),
            context=contextvars.Context(),
        )


async def _post_init(application) -> None:
    await post_init(application)
    runtime_lifecycle.start_runtime()


async def _post_stop(application) -> None:
    await runtime_lifecycle.shutdown_runtime()


def _build_bot() -> HistoryTrackingExtBot:
    return HistoryTrackingExtBot(
        token=config.TELEGRAM_BOT_TOKEN,
        request=HTTPXRequest(
            connect_timeout=config.TELEGRAM_CONNECT_TIMEOUT,
            read_timeout=config.TELEGRAM_READ_TIMEOUT,
            write_timeout=config.TELEGRAM_WRITE_TIMEOUT,
            pool_timeout=config.TELEGRAM_POOL_TIMEOUT,
        ),
        get_updates_request=HTTPXRequest(
            connection_pool_size=1,
            connect_timeout=config.TELEGRAM_GET_UPDATES_CONNECT_TIMEOUT,
            read_timeout=config.TELEGRAM_GET_UPDATES_READ_TIMEOUT,
            write_timeout=config.TELEGRAM_GET_UPDATES_WRITE_TIMEOUT,
            pool_timeout=config.TELEGRAM_GET_UPDATES_POOL_TIMEOUT,
        ),
    )


def create_application(
    settings: config.AppSettings | None = None,
    *,
    bot: HistoryTrackingExtBot | None = None,
):
    """组装 Telegram Application。

    `settings` 是显式配置：传入时先让它成为生效配置（`config.install_settings`），之后 bot 和
    所有在调用时读 `config.<NAME>` 的代码都使用它；不传则使用进程启动时从 `.env` 加载的那份。
    `bot` 用于注入预先构建好的 bot（测试里的替身），不传则按配置构建。
    调用方负责在不再需要时恢复配置，一次性使用 `config.use_settings(settings)`。
    """
    if settings is not None:
        config.install_settings(settings)

    # concurrent_updates 取有界值而不是 True（256）：取值依据见 docs/runtime.md 的「准入」。
    application = (
        ApplicationBuilder()
        .application_class(BotApplication)
        .bot(bot if bot is not None else _build_bot())
        .job_queue(FreshContextJobQueue())
        .concurrent_updates(config.TELEGRAM_CONCURRENT_UPDATES)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .build()
    )

    register_handlers(application)
    return application


def run() -> None:
    application = create_application()
    try:
        application.run_polling(
            timeout=config.TELEGRAM_GET_UPDATES_TIMEOUT,
            allowed_updates=ALLOWED_UPDATES,
        )
    except KeyboardInterrupt:
        logging.info("Bot shutdown requested by keyboard interrupt.")
