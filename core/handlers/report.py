from core.contexts import BotContext
from typing import cast, final
from collections.abc import Callable, Awaitable
from domain.models import WeatherData
from core.handlers.common import last_location
import asyncio
import re
import time
from html import escape, unescape

from loguru import logger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatType, ParseMode

from core.config import settings
from core.handlers.common import BotDependencies, fire_and_forget, join_location_args
from core.handlers.messages import send_text, topic_id
from domain.payloads import as_object
from services.telegram_rich import FEATURE_DRAFT, FEATURE_SEND, next_draft_id, rich, thinking
from utils.formatter import callback_location_token, styled_button
from utils.rich_formatter import build_report_blocks


def plain_stream_preview(text: str) -> str:
    """Strip HTML tags for surfaces that render plain text (thinking blocks).

    Streaming previews reuse the report's Telegram-HTML, but a rich draft's
    thinking block does NOT parse HTML — raw <b> tags would show literally.
    """
    return re.sub(r"</?[a-zA-Z][^<>]*>", "", text)


@final
class ReportHandlers:
    def __init__(self, deps: BotDependencies):
        self.deps = deps
        self._inline_in_progress: set[str] = set()
        self._active_drafts: dict[tuple[int, int], asyncio.Task[str]] = {}
        self._stopped_drafts: set[tuple[int, int]] = set()

    @staticmethod
    def _report_actions_keyboard(weather_data: WeatherData) -> InlineKeyboardMarkup:
        token = callback_location_token(weather_data.location_name, weather_data.coords)
        return InlineKeyboardMarkup([[
            styled_button("🌤 普通天气", callback_data=f"tq|{token}|default|0|0"),
            styled_button("🪪 天气卡片", ui_icon="detail", callback_data=f"chart|{token}|card"),
            styled_button("🔄 重试日报", callback_data=f"report|{token}"),
        ]])

    async def handle_stopped_generation(self, update: Update, context: BotContext) -> None:
        """Handle Bot API 10.3 ``stopped_message_generation`` updates."""
        _ = context
        stopped = as_object(update.api_kwargs.get("stopped_message_generation"))
        if not stopped:
            return
        chat_id = as_object(stopped.get("chat")).get("id")
        draft_id = stopped.get("draft_id")
        if not isinstance(chat_id, int) or not isinstance(draft_id, int):
            return
        key = (chat_id, draft_id)
        self._stopped_drafts.add(key)
        task = self._active_drafts.get(key)
        if task is not None and not task.done():
            _ = task.cancel()
            logger.info("Cancelled AI report draft per user stop request: chat={} draft={}", chat_id, draft_id)

    def _make_stream_editor(self, edit_func: Callable[[str], Awaitable[object]], title: str, min_interval: float = 2.0) -> Callable[[str], Awaitable[None]]:
        """Build a throttled on_progress callback that live-edits one message.

        Telegram rate-limits message edits, so partial output is flushed at
        most every min_interval seconds; chunks are HTML-sanitized first.
        """
        last_time = 0.0
        last_text = ""
        svc = self.deps.llm_service

        async def on_progress(partial: str) -> None:
            now = time.monotonic()
            nonlocal last_time, last_text
            if now - last_time < min_interval:
                return
            preview = svc.preview_stream_text(partial)
            if not preview or preview == last_text:
                return
            last_time = now
            last_text = preview
            try:
                _ = await edit_func(f"{title}\n\n{preview} ⏳")
            except Exception as e:
                logger.debug(f"Stream edit failed: {e}")

        return on_progress

    async def report(self, update: Update, context: BotContext):
        """Handle /report command for AI-generated summary."""
        if not context.args:
            last = last_location(context.chat_data, context.user_data)
            if not last.get("coords"):
                _ = await send_text(
                    update, context, "请提供城市名称，例如：<code>/report 北京</code>", parse_mode=ParseMode.HTML
                )
                return
            location = last["coords"]
        else:
            location = join_location_args(list(context.args))

        message = update.effective_message
        if message:
            fire_and_forget(context, message.set_reaction("👀"))

        if not self.deps.llm_service.provider:
            _ = await send_text(update, context, "⚠️ AI 天气日报功能尚未配置。")
            return

        if update.effective_chat is None:
            return
        checker = getattr(self.deps.llm_service, "check_user_quota", None)
        recorder = getattr(self.deps.llm_service, "record_user_call", None)
        scope_key = str(update.effective_user.id if update.effective_user else update.effective_chat.id)
        if callable(checker):
            quota_msg = checker(scope_key)
            if isinstance(quota_msg, str) and quota_msg:
                _ = await send_text(update, context, quota_msg)
                return
        fire_and_forget(
            context,
            context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING),
        )

        try:
            weather_data = await self.deps.weather_service.get_fused_weather(location, profile="full")
            if not weather_data:
                _ = await send_text(update, context, f"❌ 未找到城市：{location}")
                return
            if callable(recorder):
                _ = recorder(scope_key)
            await self.send_report_for_weather(update, context, weather_data)
        except Exception as e:
            logger.error(f"Report generation failed: {e}")
            try:
                from telegram import InlineKeyboardMarkup

                from utils.formatter import callback_location_token, styled_button

                token = callback_location_token(location)
                _ = await send_text(
                    update,
                    context,
                    "❌ 生成日报失败。",
                    reply_markup=InlineKeyboardMarkup([[
                        styled_button("🔄 重试", callback_data=f"report|{token}"),
                        styled_button("🌤 普通天气", callback_data=f"tq|{token}|default|0|0"),
                    ]]),
                )
            except Exception as fallback_error:
                logger.error(f"Report fallback send failed: {fallback_error}")

    async def _stream_via_rich_draft(
        self,
        update: Update,
        context: BotContext,
        weather_data: WeatherData,
        title_html: str,
        plain_title: str,
    ) -> bool:
        """Stream with sendRichMessageDraft, then persist with sendRichMessage.

        Drafts are a private-chat-only 30-second animated preview that is never
        stored, so the final message must still be sent explicitly. Returns
        False before anything is shown if the capability is unavailable, so the
        caller can use the placeholder+edit path instead.
        """
        chat = update.effective_chat
        if (
            not settings.enable_rich_report_streaming
            or chat is None
            or chat.type != ChatType.PRIVATE
            or not rich.supports(FEATURE_DRAFT)
            or not rich.supports(FEATURE_SEND)
        ):
            return False

        draft_id = next_draft_id()
        thread = topic_id(update)
        state = {"last_time": 0.0, "alive": True}
        draft_key = (chat.id, draft_id)

        # Probe once with an empty-ish draft: if the server rejects it we can
        # still fall back before the user has seen anything.
        if not await rich.stream_draft(
            context.bot,
            chat.id,
            draft_id,
            blocks=[thinking("正在读取天气数据…")],
            message_thread_id=thread,
            can_stop=True,
        ):
            return False

        async def on_progress(partial: str):
            if not state["alive"] or draft_key in self._stopped_drafts:
                return
            now = time.monotonic()
            if now - state["last_time"] < 1.2:
                return
            state["last_time"] = now
            preview = plain_stream_preview(self.deps.llm_service.preview_stream_text(partial))
            if not preview:
                return
            if not await rich.stream_draft(
                context.bot,
                chat.id,
                draft_id,
                blocks=[thinking(preview)],
                message_thread_id=thread,
                can_stop=True,
            ):
                state["alive"] = False

        gen_task: asyncio.Task[str] = asyncio.create_task(
            self.deps.llm_service.generate_weather_report(weather_data, on_progress=on_progress)
        )
        self._active_drafts[draft_key] = gen_task
        try:
            report_text = await gen_task
        except asyncio.CancelledError:
            if draft_key in self._stopped_drafts:
                return True
            raise
        finally:
            _ = self._active_drafts.pop(draft_key, None)

        if draft_key in self._stopped_drafts:
            self._stopped_drafts.discard(draft_key)
            return True

        # The draft expires on its own; deliver the finished report as rich
        # BLOCKS (never rich html= — that collapses newlines into one blob).
        blocks = build_report_blocks(
            report_text, title=plain_title, weather=weather_data, collapse_tail=True
        )
        reply_markup = self._report_actions_keyboard(weather_data)
        if await rich.send_rich(
            context.bot,
            chat.id,
            blocks=blocks,
            message_thread_id=thread,
            reply_markup=reply_markup,
        ) is not None:
            return True
        _ = await send_text(
            update,
            context,
            f"{title_html}\n\n{report_text}",
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
        return True

    async def _peek_cached(self, weather_data: WeatherData) -> str | None:
        raw_peek = cast(object, getattr(self.deps.llm_service, "peek_cached_report", None))
        if callable(raw_peek):
            try:
                peek_fn = cast(Callable[[WeatherData], Awaitable[str | None]], raw_peek)
                cached = await peek_fn(weather_data)
                if isinstance(cached, str) and cached:
                    return cached
            except Exception:
                return None
        return None

    async def send_report_for_weather(
        self,
        update: Update,
        context: BotContext,
        weather_data: WeatherData,
    ):
        """Send a streaming AI report into the chat (shared by /report and buttons)."""
        title = f"🤖 <b>{escape(weather_data.location_name)} 天气日报</b>"
        plain_title = f"🤖 {weather_data.location_name} 天气日报"
        reply_markup = self._report_actions_keyboard(weather_data)

        # Fast path: deliver a cached report in one single message without
        # flashing a draft or placeholder message.
        cached_report = await self._peek_cached(weather_data)
        if cached_report is not None:
            chat = update.effective_chat
            thread = topic_id(update)
            if chat is not None and rich.supports(FEATURE_SEND):
                blocks = build_report_blocks(
                    cached_report, title=plain_title, weather=weather_data, collapse_tail=True
                )
                if await rich.send_rich(
                    context.bot,
                    chat.id,
                    blocks=blocks,
                    message_thread_id=thread,
                    reply_markup=reply_markup,
                ) is not None:
                    return
            _ = await send_text(
                update,
                context,
                f"{title}\n\n{cached_report}",
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
            return

        if await self._stream_via_rich_draft(update, context, weather_data, title, plain_title):
            return
        placeholder = await send_text(
            update,
            context,
            f"{title}\n\n⏳ 正在生成 AI 天气日报...",
            parse_mode=ParseMode.HTML,
        )

        on_progress = None
        if placeholder is not None:
            async def edit_placeholder(text_html: str):
                _ = await placeholder.edit_text(text_html, parse_mode=ParseMode.HTML)

            on_progress = self._make_stream_editor(edit_placeholder, title)

        report_text = await self.deps.llm_service.generate_weather_report(
            weather_data,
            on_progress=on_progress,
        )

        final_html = f"{title}\n\n{report_text}"
        final_plain = f"🤖 {weather_data.location_name} 天气日报\n\n{report_text}"
        if placeholder is not None:
            # Rich BLOCKS edit first (rich html= collapses newlines); plain
            # HTML edit as the fallback.
            if await rich.edit_rich(
                context.bot,
                chat_id=placeholder.chat_id,
                message_id=placeholder.message_id,
                blocks=build_report_blocks(
                    report_text,
                    title=plain_title,
                    weather=weather_data,
                    collapse_tail=True,
                ),
                reply_markup=reply_markup,
            ):
                return
            try:
                _ = await placeholder.edit_text(final_html, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except Exception as e:
                if "Message is not modified" in str(e):
                    return
                logger.warning(f"HTML edit failed, using plain text: {e}")
                try:
                    _ = await placeholder.edit_text(final_plain, reply_markup=reply_markup)
                except Exception as edit_error:
                    logger.error(f"Report final edit failed: {edit_error}")
                    _ = await send_text(update, context, final_plain, parse_mode=None, reply_markup=reply_markup)
        else:
            try:
                _ = await send_text(update, context, final_html, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except Exception as e:
                logger.warning(f"HTML parsing failed, using plain text: {e}")
                _ = await send_text(update, context, final_plain, parse_mode=None, reply_markup=reply_markup)

    async def handle_chosen_inline_result(self, update: Update, context: BotContext):
        """Generate AI reports after the user chooses an inline AI placeholder."""
        if update.chosen_inline_result is None:
            return
        result_id = update.chosen_inline_result.result_id
        inline_message_id = update.chosen_inline_result.inline_message_id

        logger.info(f"Received Chosen Inline Result: {result_id}, MsgID: {inline_message_id}")

        if not result_id.startswith("ai_report:"):
            logger.debug("Not an AI report trigger.")
            return

        location = result_id.split(":", 1)[1]
        if not inline_message_id:
            logger.error("No inline_message_id found to edit.")
            return

        await self.send_inline_report(context, location, inline_message_id)

    async def send_inline_report(self, context: BotContext, location: str, inline_message_id: str) -> None:
        """Edit the shared inline message for either selection or button callbacks."""
        if inline_message_id in self._inline_in_progress:
            return
        self._inline_in_progress.add(inline_message_id)
        token = callback_location_token(location)
        weather_button = InlineKeyboardButton("🌤 普通天气", callback_data=f"tq|{token}|default|0|0")
        retry_keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 重试日报", callback_data=f"report|{token}"), weather_button,
        ]])
        loading_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⏳ 生成中…", callback_data="noop")]])

        async def edit_notice(text: str) -> None:
            _ = await context.bot.edit_message_text(
                inline_message_id=inline_message_id, text=text, reply_markup=retry_keyboard,
            )

        try:
            if not self.deps.llm_service.provider:
                await edit_notice("⚠️ AI 天气日报功能尚未配置。")
                return
            weather_data = await self.deps.weather_service.get_fused_weather(location, profile="full")
            if not weather_data:
                await edit_notice(f"❌ 获取数据失败：{location}")
                return

            title = f"🤖 <b>{escape(weather_data.location_name)} 天气日报</b>"
            cached_report = await self._peek_cached(weather_data)
            if cached_report is not None:
                report_text = cached_report
            else:
                _ = await context.bot.edit_message_text(
                    inline_message_id=inline_message_id, text="⏳ 正在读取天气并生成 AI 日报…",
                    reply_markup=loading_keyboard,
                )

                async def edit_inline(text_html: str):
                    _ = await context.bot.edit_message_text(
                        inline_message_id=inline_message_id,
                        text=text_html,
                        parse_mode=ParseMode.HTML,
                        reply_markup=loading_keyboard,
                    )

                # Inline edits share stricter rate limits; throttle harder.
                on_progress = self._make_stream_editor(edit_inline, title, min_interval=2.5)

                result = await self.deps.llm_service.generate_weather_report_result(
                    weather_data,
                    on_progress=on_progress,
                )
                if not result.available or not result.text:
                    await edit_notice({
                        "report_timeout": "⏱️ AI 响应超时，请重试。",
                        "report_empty": "❌ AI 未返回有效正文，请重试。",
                        "report_incomplete": "❌ AI 输出未完成，请重试。",
                    }.get(result.error or "", "❌ 生成日报失败，请稍后重试。"))
                    return
                report_text = result.text
            final_keyboard = InlineKeyboardMarkup([[weather_button]])
            if await rich.edit_rich(
                context.bot,
                inline_message_id=inline_message_id,
                blocks=build_report_blocks(
                    report_text,
                    title=f"🤖 {weather_data.location_name} 天气日报",
                    weather=weather_data,
                    collapse_tail=True,
                ),
                reply_markup=final_keyboard,
            ):
                return
            try:
                _ = await context.bot.edit_message_text(
                    inline_message_id=inline_message_id,
                    text=f"{title}\n\n{report_text}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=final_keyboard,
                )
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    return
                logger.warning(f"HTML parsing failed in inline mode, using plain text: {e}")
                _ = await context.bot.edit_message_text(
                    inline_message_id=inline_message_id,
                    text=f"🤖 {weather_data.location_name} 天气日报\n\n{unescape(plain_stream_preview(report_text))}",
                    parse_mode=None,
                    reply_markup=final_keyboard,
                )
        except Exception as e:
            logger.error(f"Async inline generation failed: {e}")
            try:
                await edit_notice("❌ 生成失败，请稍后重试。")
            except Exception:
                pass
        finally:
            self._inline_in_progress.discard(inline_message_id)
