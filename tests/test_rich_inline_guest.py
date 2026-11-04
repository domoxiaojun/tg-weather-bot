import os
import unittest
from typing import override
from unittest.mock import patch

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from telegram import Location, Update

from core.config import settings
from core.handlers.common import BotDependencies
from core.handlers.guest import GuestHandlers, extract_guest_request
from core.handlers.inline import InlineHandlers
from domain.payloads import as_object, as_objects
from services.telegram_rich import RichMessenger, input_rich_message_content, paragraph, rich
from tests.support import FakeReports, FakeWeather, TelegramHarness, sample_weather


class RichQueryPayloadTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg: TelegramHarness = TelegramHarness()
        self.weather: FakeWeather = FakeWeather(sample_weather())
        self.deps: BotDependencies = BotDependencies(self.weather, FakeReports())

    @override
    async def asyncSetUp(self) -> None:
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        await self.tg.close()

    def test_input_rich_message_content_wire_shape(self) -> None:
        content = input_rich_message_content(blocks=[paragraph("hello")])
        blocks = as_objects(as_object(content["rich_message"])["blocks"])
        self.assertEqual(blocks[0]["text"], "hello")
        self.assertNotIn("message_text", content)

    async def test_inline_handler_answers_every_weather_article_with_rich_content(self) -> None:
        await InlineHandlers(self.deps).handle_inline_query(self.tg.inline_update("珠海"), self.tg.context(None))
        payloads = self.tg.payloads("answerInlineQuery")
        self.assertEqual(len(payloads), 1)
        results = as_objects(payloads[0]["results"])
        self.assertGreaterEqual(len(results), 6)
        for result in results:
            self.assertIn("rich_message", as_object(result["input_message_content"]))

    async def test_typed_city_overrides_mobile_inline_location(self) -> None:
        await InlineHandlers(self.deps).handle_inline_query(
            self.tg.inline_update("北京", Location(113.57, 22.27)), self.tg.context(None),
        )
        self.assertEqual(self.weather.locations, ["北京"])

    async def test_empty_mobile_inline_query_uses_current_location(self) -> None:
        await InlineHandlers(self.deps).handle_inline_query(
            self.tg.inline_update("", Location(113.57, 22.27)), self.tg.context(None),
        )
        self.assertEqual(self.weather.locations, ["113.57,22.27"])

    async def test_inline_rich_rejection_retries_plain_results(self) -> None:
        self.tg.errors["answerInlineQuery"] = (400, "RICH_MESSAGE_INVALID")
        self.tg.once_errors.add("answerInlineQuery")
        await InlineHandlers(self.deps).handle_inline_query(self.tg.inline_update(""), self.tg.context(None))
        self.assertEqual(len(self.tg.payloads("answerInlineQuery")), 2)
        results = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])
        self.assertIn("message_text", as_object(results[0]["input_message_content"]))

    async def test_transport_uses_independent_inline_endpoint(self) -> None:
        answered = await RichMessenger().answer_inline_query(
            self.tg.bot, "qid", [{"type": "article", "id": "1", "title": "t"}], cache_time=1,
        )
        self.assertTrue(answered)
        self.assertEqual(self.tg.payloads("answerInlineQuery")[0]["inline_query_id"], "qid")

    def test_extracts_mention_and_reply_context(self) -> None:
        direct = self.tg.message("@DomoWeatherBot 珠海 明天")
        self.assertEqual(extract_guest_request(direct, "DomoWeatherBot"), "珠海 明天")
        summon = self.tg.message("@domoweatherbot", reply=self.tg.message("北京 24h"))
        self.assertEqual(extract_guest_request(summon, "DomoWeatherBot"), "北京 24h")

    async def test_guest_handler_answers_with_rich_weather_result(self) -> None:
        message = self.tg.message("@DomoWeatherBot 珠海", guest="guest-query-1")
        await GuestHandlers(self.deps).handle_guest_message(Update(1, guest_message=message), self.tg.context())
        payloads = self.tg.payloads("answerGuestQuery")
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["guest_query_id"], "guest-query-1")
        result = as_object(payloads[0]["result"])
        self.assertIn("rich_message", as_object(result["input_message_content"]))

    async def test_guest_mode_plain_fallback_when_rich_is_disabled(self) -> None:
        with patch.object(settings, "enable_rich_messages", False):
            message = self.tg.message("@DomoWeatherBot 珠海", guest="guest-query-2")
            await GuestHandlers(self.deps).handle_guest_message(Update(1, guest_message=message), self.tg.context())
        payloads = self.tg.payloads("answerGuestQuery")
        self.assertEqual(len(payloads), 1)
        result = as_object(payloads[0]["result"])
        self.assertIn("message_text", as_object(result["input_message_content"]))
