from core.contexts import BotApplication, BotContext, Data
import asyncio
import os
import warnings
from copy import deepcopy

from loguru import logger
from telegram import BotCommand, BotCommandScope, Update, __version__ as ptb_version
from collections.abc import Awaitable, Callable, Sequence
from typing import cast
from domain.payloads import ObjectMap
from telegram.constants import BOT_API_VERSION
from telegram.warnings import PTBUserWarning
from telegram.ext import (
    ApplicationBuilder, JobQueue,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from core.config import settings
from core.contexts import context_types
from core.handlers.callbacks import CallbackHandlers
from core.handlers.guide import help_command as guide_help_command
from core.handlers.guest import GuestHandlers
from core.handlers.common import BotDependencies
from core.handlers.inline import InlineHandlers
from core.handlers.report import ReportHandlers
from core.handlers.subscriptions import SubscriptionHandlers
from core.handlers.weather import WeatherHandlers
from services.fusion import WeatherFusionService
from services.external_api import ExternalWeatherApi
from services.mcp_http import WeatherMCPListener
from services.llm import LLMService
from services.health import HealthMonitor, register_monitor, unregister_monitor
from utils.cache import cache
from utils.persistence_backup import (
    AtomicPicklePersistence,
    preserve_pre_migration_backup,
    recover_corrupted_persistence,
    rotate_persistence_backups,
)
from utils.weather_icons import describe_custom_emoji_status, reload_custom_emoji_map

PERSISTENCE_PATH = "data/bot_data.pickle"


# Commands whose replies are personal bookkeeping (ephemeral in groups).
_EPHEMERAL_COMMANDS = {"daily_sub", "daily_my", "daily_unsub", "rain_sub", "rain_my", "rain_unsub"}

# Shown on the bot's profile page before anyone talks to it.
BOT_SHORT_DESCRIPTION = "全球天气查询 · 降雨提醒 · 官方预警推送 · AI 天气日报"
BOT_DESCRIPTION = (
    "🌤 DomoWeather —— 和风天气 + 彩云天气双源融合的天气助手。\n\n"
    + "• 发送城市名或位置即可查天气，支持逐小时 / 未来 15 天 / 生活指数 / 降水趋势图\n"
    + "• 订阅降雨提醒：即将下雨时通知你，并推送官方灾害预警\n"
    + "• 订阅早安简报：每天固定时间收到 AI 撰写的天气日报\n\n"
    + "发送 /start 开始使用。"
)


def weather_commands() -> list[BotCommand]:
    from telegram import BotCommand

    return [
        BotCommand("tq", "天气查询 - /tq [城市] [参数]"),
        BotCommand("card", "天气卡片 - /card [城市]"),
        BotCommand("compare", "多城对比 - /compare 北京 上海"),
        BotCommand("cities", "常用城市 - 一键切城与对比"),
        BotCommand("chart", "趋势图 - /chart [城市] [daily|rain|minutely|card]"),
        BotCommand("report", "AI天气日报 - /report [城市]"),
        BotCommand("typhoon", "台风查询 - /typhoon [城市]"),
        BotCommand("tide", "潮汐查询 - /tide [沿海城市]"),
        BotCommand("help", "使用指南 - 全部玩法与按钮说明"),
    ]


def _subscription_commands() -> list[BotCommand]:
    from telegram import BotCommand

    return [
        BotCommand("rain_sub", "订阅降雨提醒 - /rain_sub [城市] [档位]"),
        BotCommand("rain_my", "我的降雨提醒 - 查看并取消"),
        BotCommand("rain_unsub", "取消降雨提醒 - /rain_unsub [城市]"),
        BotCommand("daily_sub", "订阅早安简报 - /daily_sub [城市] [HH:MM]"),
        BotCommand("daily_my", "我的早安订阅 - 查看并取消"),
        BotCommand("daily_unsub", "取消早安简报 - /daily_unsub [城市]"),
    ]


async def _set_commands(application: BotApplication, commands: Sequence[BotCommand], scope: BotCommandScope | None = None) -> None:
    """Register a command list, adding the 10.2 is_ephemeral flag when possible."""
    if settings.enable_ephemeral_messages:
        payload = [
            {
                "command": command.command,
                "description": command.description,
                **({"is_ephemeral": True} if command.command in _EPHEMERAL_COMMANDS else {}),
            }
            for command in commands
        ]
        api_kwargs: ObjectMap = {"commands": payload}
        if scope is not None:
            api_kwargs["scope"] = scope.to_dict()
        try:
            # PTB warns that setMyCommands has a typed wrapper, but the wrapper
            # cannot carry the Bot API 10.2 is_ephemeral flag — expected here.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", PTBUserWarning)
                _ = cast(object, await application.bot.do_api_request("setMyCommands", api_kwargs=api_kwargs))
            return
        except Exception as error:
            logger.warning(f"设置 ephemeral 命令标记失败，回退标准注册: {error}")

    _ = await application.bot.set_my_commands(commands, scope=scope)


async def _register_bot_commands(application: BotApplication):
    """Register scoped command lists and the profile descriptions on startup."""
    from telegram import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats

    start_command = BotCommand("start", "开始使用 - 查看帮助信息")
    private_commands = [start_command, *weather_commands(), *_subscription_commands()]
    # Groups get a shorter menu: /start's location keyboard is private-only and
    # a long list clutters the group command popup.
    group_commands = [*weather_commands(), *_subscription_commands()]

    async def _reg_commands() -> None:
        try:
            _ = await asyncio.gather(
                _set_commands(application, private_commands, BotCommandScopeAllPrivateChats()),
                _set_commands(application, group_commands, BotCommandScopeAllGroupChats()),
                _set_commands(application, private_commands),
            )
            logger.info("✅ Bot命令已按私聊/群聊分别注册到Telegram")
        except Exception as error:
            logger.warning(f"命令注册失败: {error}")

    async def _reg_profile(setter: object, value: str, label: str) -> None:
        try:
            call = cast(Callable[[str], Awaitable[object]], setter)
            _ = await call(value)
        except Exception as error:
            logger.warning(f"设置 Bot {label} 失败: {error}")

    async def _sync_settings() -> None:
        if not settings.auto_sync_bot_settings:
            return
        from services.telegram_rich import rich

        synced = await rich.set_my_settings(
            application.bot,
            supports_inline_queries=True,
            inline_query_placeholder="输入城市名，如：北京 明天 / 台风 / 潮汐",
            needs_inline_query_location=True,
            inline_feedback_share_denominator=1,
            supports_guest_queries=settings.enable_guest_mode,
            has_topics_enabled=True if settings.enable_private_topic_sidebar else None,
            has_topic_sidebar=True if settings.enable_private_topic_sidebar else None,
        )
        if synced:
            logger.info("✅ Bot API 10.5 setMySettings 已同步")

    async def _check_guest_info() -> None:
        if not settings.enable_guest_mode:
            return
        from services.telegram_rich import rich

        info = await rich.get_bot_full_info(application.bot)
        if info is not None:
            if info.get("supports_guest_queries"):
                logger.info("✅ Telegram Guest Mode 已启用")
            else:
                logger.warning(
                    "Guest Mode 代码已就绪，但 BotFather 尚未开启；"
                    + "可开启 AUTO_SYNC_BOT_SETTINGS=true 或在 BotFather MiniApp > Bot Settings > Guest Mode 中启用"
                )
            if info.get("has_topic_sidebar"):
                logger.info("✅ Telegram 私聊话题侧边栏（Bot API 10.5）已启用")

    _ = await asyncio.gather(
        _reg_commands(),
        _reg_profile(application.bot.set_my_short_description, BOT_SHORT_DESCRIPTION, "短描述"),
        _reg_profile(application.bot.set_my_description, BOT_DESCRIPTION, "描述"),
        _sync_settings(),
        _check_guest_info(),
    )


def create_app() -> BotApplication:
    """Factory to create the PTB Application."""
    logger.info(
        "Telegram client: python-telegram-bot {} (typed Bot API support {})",
        ptb_version,
        BOT_API_VERSION,
    )
    # Prefer a fresh map each process start (upload/redeploy without code change).
    reload_custom_emoji_map()
    logger.info(describe_custom_emoji_status())
    os.makedirs("data", exist_ok=True)
    # Recover automatically from a truncated pickle before rotating backups.
    _ = recover_corrupted_persistence(PERSISTENCE_PATH, settings.persistence_backup_count)
    # Snapshot the previous run's subscriptions before PTB starts rewriting it.
    rotate_persistence_backups(PERSISTENCE_PATH, settings.persistence_backup_count)
    persistence = AtomicPicklePersistence[Data, Data, Data](filepath=PERSISTENCE_PATH, context_types=context_types())

    weather_service = WeatherFusionService()
    deps = BotDependencies(
        weather_service=weather_service,
        llm_service=LLMService(),
    )
    health = HealthMonitor()
    external_api = ExternalWeatherApi(deps.weather_service, deps.llm_service, health=health)

    mcp_listener = WeatherMCPListener(external_api, weather_service)

    async def post_init(application: BotApplication):
        from domain.subscriptions import validate_subscriptions
        if any("subscriptions_v2" not in data and ("subs" in data or "daily_subs" in data) for data in application.chat_data.values()):
            _ = preserve_pre_migration_backup(PERSISTENCE_PATH)
        dirty_count = 0
        for chat_id, data in application.chat_data.items():
            before = deepcopy(data)
            validate_subscriptions(data)
            if data != before:
                dirty_count += 1
                application.mark_data_for_update_persistence(chat_ids=chat_id)
                await persistence.update_chat_data(chat_id, deepcopy(data))
        if dirty_count:
            await persistence.flush()
        register_monitor(application, health)
        await health.start()
        _ = await asyncio.gather(
            _register_bot_commands(application),
            external_api.start(),
            mcp_listener.start(),
        )
        health.set_subsystem("external_api", "running" if settings.weather_api_enabled else "disabled")
        health.set_subsystem("mcp", "running" if settings.weather_mcp_enabled else "disabled")

    async def close_resources(application: BotApplication):
        from services.chart_cache import shutdown_chart_executor

        for label, closer in (
            ("mcp_listener", mcp_listener.stop),
            ("external_api", external_api.stop),
            ("health", health.stop),
        ):
            try:
                await closer()
            except Exception as error:
                logger.warning("Shutdown step {} failed: {}", label, type(error).__name__)
        unregister_monitor(application)
        await cache.cancel_inflight()
        _ = await asyncio.gather(
            deps.weather_service.aclose(),
            deps.llm_service.aclose(),
            return_exceptions=True,
        )
        await cache.close()
        shutdown_chart_executor()

    builder = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .persistence(persistence)
        .context_types(context_types())
        .job_queue(JobQueue[BotContext]())
        # Bounded concurrency: PTB defaults to strictly serial updates, so one
        # 60s AI report would freeze every other user until it finished.
        .concurrent_updates(16)
    )

    # Pushes fan out to every subscriber at once; without a limiter that trips
    # Telegram's flood control. aiolimiter ships with python-telegram-bot[all].
    from telegram.ext import AIORateLimiter
    # Builder erases the ExtBot rate-limit argument generic on the disabled path.
    configured = builder.rate_limiter(AIORateLimiter()) if settings.enable_rate_limiter else builder

    app = cast(BotApplication, configured.build())
    app.post_init = post_init
    app.post_shutdown = close_resources

    reports = ReportHandlers(deps)
    weather = WeatherHandlers(deps, report_handlers=reports)
    inline = InlineHandlers(deps)
    guest = GuestHandlers(deps)
    subscriptions = SubscriptionHandlers(deps)
    callbacks = CallbackHandlers(
        deps,
        weather_handlers=weather,
        report_handlers=reports,
        subscription_handlers=subscriptions,
    )

    # Bot API 10.3 stopped_message_generation lives in update.api_kwargs under PTB 22.8.
    app.add_handler(TypeHandler(Update, reports.handle_stopped_generation), group=-1)
    if settings.enable_guest_mode:
        # Guest updates can contain command-like text and can belong to private
        # chats, so they must win group 0 before normal command/text handlers.
        app.add_handler(
            MessageHandler(filters.UpdateType.GUEST_MESSAGE, guest.handle_guest_message)
        )
    app.add_handler(MessageHandler(filters.StatusUpdate.WRITE_ACCESS_ALLOWED, weather.handle_write_access_allowed))
    app.add_handler(CommandHandler("start", weather.start))
    app.add_handler(CommandHandler("help", guide_help_command))
    app.add_handler(CommandHandler("diag", weather.diag))
    app.add_handler(CommandHandler("tq", weather.handle_weather_request))
    app.add_handler(CommandHandler("card", weather.card))
    app.add_handler(CommandHandler("compare", weather.compare))
    app.add_handler(CommandHandler("cities", weather.cities))
    app.add_handler(CommandHandler("chart", weather.chart))
    app.add_handler(CommandHandler("report", reports.report))
    app.add_handler(CommandHandler("typhoon", weather.typhoon))
    app.add_handler(CommandHandler("tide", weather.tide))
    app.add_handler(CommandHandler("daily_sub", subscriptions.daily_sub))
    app.add_handler(CommandHandler("daily_unsub", subscriptions.daily_unsub))
    app.add_handler(CommandHandler("daily_my", subscriptions.daily_my))
    app.add_handler(CommandHandler("rain_sub", subscriptions.rain_sub))
    app.add_handler(CommandHandler("rain_unsub", subscriptions.rain_unsub))
    app.add_handler(CommandHandler("rain_my", subscriptions.rain_my))
    app.add_handler(MessageHandler(filters.LOCATION, weather.handle_weather_request))
    # 私聊里直接发城市名即可查询（不影响群聊与命令）
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
            weather.handle_private_text,
        )
    )
    # 群聊中被显式 @bot 提及时同样支持城市名与自然口语提问
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & (filters.ChatType.GROUP | filters.ChatType.SUPERGROUP),
            weather.handle_group_mention,
        )
    )
    # 私聊打错命令兜底（真命令已被上面的 CommandHandler 消费，不会到这里）
    app.add_handler(
        MessageHandler(filters.COMMAND & filters.ChatType.PRIVATE, weather.handle_unknown_command)
    )
    app.add_handler(CallbackQueryHandler(callbacks.handle_callback))
    app.add_handler(InlineQueryHandler(inline.handle_inline_query))
    app.add_handler(ChosenInlineResultHandler(reports.handle_chosen_inline_result))

    from core.scheduler import setup_scheduler

    setup_scheduler(app, deps.weather_service, deps.llm_service, health=health)

    async def handle_error(update: object, context: BotContext) -> None:
        logger.opt(exception=context.error).error("Unhandled Telegram update error")

        # Give the user minimal feedback instead of silence.
        chat = update.effective_chat if isinstance(update, Update) else None
        if chat is not None:
            try:
                _ = await context.bot.send_message(chat_id=chat.id, text="❌ 处理请求时出错，请稍后重试。")
            except Exception:
                pass

        # Forward unexpected failures to the configured admin.
        if settings.super_admin_id and chat is not None and chat.id != settings.super_admin_id:
            try:
                _ = await context.bot.send_message(
                    chat_id=settings.super_admin_id,
                    text=f"⚠️ Bot error: {type(context.error).__name__}（详情请查看服务端日志）",
                    disable_notification=True,
                )
            except Exception:
                pass

    app.add_error_handler(handle_error)

    return app
