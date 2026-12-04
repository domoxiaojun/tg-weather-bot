"""Inline AI reports work from both selection feedback and keyboard callbacks."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import asyncio
import unittest
from unittest.mock import patch
from typing import final, override

from telegram import ChosenInlineResult, Update, User

from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import BotDependencies
from core.handlers.inline import InlineHandlers
from core.handlers.report import ReportHandlers
from domain.payloads import as_object, as_objects
from services.llm import WeatherReportResult
from services.telegram_rich import rich
from tests.support import FakeReports, FakeWeather, TelegramHarness, override_settings, sample_weather


@final
class InlineReportTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg = TelegramHarness()
        self.weather = FakeWeather(sample_weather())
        self.reports = FakeReports(WeatherReportResult(True, text="🌤 <b>今天多云</b>，适合出行。"))
        self.deps = BotDependencies(self.weather, self.reports)
        self.handler = ReportHandlers(self.deps)
        self.callbacks = CallbackHandlers(self.deps, report_handlers=self.handler)

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        await self.tg.close()

    def chosen(self, *, message_id: str | None = "inline-1") -> Update:
        return Update(1, chosen_inline_result=ChosenInlineResult(
            "ai_report:113.57,22.27", User(42, "User", False), "珠海", inline_message_id=message_id,
        ))

    async def test_inline_card_button_edits_original_message(self) -> None:
        await self.callbacks.handle_callback(self.tg.callback_update("report|113.57,22.27", inline=True), self.tg.context(None))
        self.assertEqual(self.reports.calls, 1)
        self.assertEqual(self.weather.locations, ["113.57,22.27"])
        self.assertTrue(self.tg.payloads("answerCallbackQuery"))
        edits = self.tg.payloads("editMessageText")
        self.assertIn("rich_message", edits[-1])
        self.assertIn("今天多云", str(edits[-1]))
        self.assertNotIn("noop", str(edits[-1]["reply_markup"]))
        for edit in edits:
            self.assertEqual(edit["inline_message_id"], "inline-1")
            self.assertNotIn("chat_id", edit)
        self.assertFalse(self.tg.payloads("sendMessage"))

    async def test_chosen_result_uses_same_path_and_plain_fallback(self) -> None:
        with override_settings(enable_rich_messages=False):
            await self.handler.handle_chosen_inline_result(self.chosen(), self.tg.context(None))
        final = self.tg.payloads("editMessageText")[-1]
        self.assertEqual(final["parse_mode"], "HTML")
        self.assertIn("今天多云", str(final["text"]))
        self.assertEqual(self.reports.calls, 1)

    async def test_missing_feedback_can_be_triggered_by_placeholder_button(self) -> None:
        await InlineHandlers(self.deps).handle_inline_query(self.tg.inline_update("珠海"), self.tg.context(None))
        results = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])
        ai = next(result for result in results if str(result["id"]).startswith("ai_report:"))
        keyboard = as_object(ai["reply_markup"])
        self.assertIn("report|113.57,22.27", str(keyboard))
        self.assertNotIn("noop", str(keyboard))
        await self.callbacks.handle_callback(self.tg.callback_update("report|113.57,22.27", inline=True), self.tg.context(None))
        self.assertEqual(self.reports.calls, 1)

    async def test_unconfigured_provider_hides_placeholder_and_handles_old_button(self) -> None:
        self.reports.provider = None
        await InlineHandlers(self.deps).handle_inline_query(self.tg.inline_update("珠海"), self.tg.context(None))
        results = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])
        self.assertFalse(any(str(result["id"]).startswith("ai_report:") for result in results))
        await self.callbacks.handle_callback(self.tg.callback_update("report|113.57,22.27", inline=True), self.tg.context(None))
        self.assertEqual(self.reports.calls, 0)
        self.assertFalse(self.tg.payloads("editMessageText"))

    async def test_weather_and_generation_failures_replace_spinner_with_retry(self) -> None:
        for error in ("weather", "exception", "report_timeout", "report_empty", "report_incomplete"):
            with self.subTest(error=error):
                self.weather.weather = None if error == "weather" else sample_weather()
                self.weather.error = RuntimeError("offline") if error == "exception" else None
                self.reports.result = WeatherReportResult(False, error=error)
                await self.handler.handle_chosen_inline_result(self.chosen(), self.tg.context(None))
                final = self.tg.payloads("editMessageText")[-1]
                self.assertIn("重试", str(final["text"]) + str(final["reply_markup"]))
                self.assertIn("report|113.57,22.27", str(final["reply_markup"]))
                self.assertNotIn("noop", str(final["reply_markup"]))

    async def test_duplicate_chosen_and_button_updates_generate_once(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold(*_args: object, **_kwargs: object) -> WeatherReportResult:
            started.set()
            _ = await release.wait()
            return self.reports.result

        with patch.object(self.reports, "generate_weather_report_result", side_effect=hold) as generate:
            first = asyncio.create_task(self.handler.handle_chosen_inline_result(self.chosen(), self.tg.context(None)))
            try:
                _ = await asyncio.wait_for(started.wait(), timeout=2)
                await self.callbacks.handle_callback(self.tg.callback_update("report|113.57,22.27", inline=True), self.tg.context(None))
                self.assertEqual(generate.await_count, 1)
            finally:
                release.set()
                await first

    async def test_missing_inline_id_does_not_generate(self) -> None:
        await self.handler.handle_chosen_inline_result(self.chosen(message_id=None), self.tg.context(None))
        self.assertEqual(self.reports.calls, 0)
        self.assertFalse(self.weather.locations)

    async def test_normal_chat_report_still_sends_separate_message(self) -> None:
        with override_settings(enable_rich_report_streaming=False):
            await self.callbacks.handle_callback(self.tg.callback_update("report|113.57,22.27"), self.tg.context())
        self.assertEqual(self.reports.calls, 1)
        self.assertTrue(self.tg.payloads("sendMessage"))
