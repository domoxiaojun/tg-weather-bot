"""Bot API 10.4 callback privacy and Rich quote input via PTB 22.8."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import unittest
from typing import final, override

from telegram import Message, TextQuote

from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import BotDependencies
from core.handlers.guest import extract_guest_request
from services.telegram_rich import FEATURE_CALLBACK_EPHEMERAL, FEATURE_EPHEMERAL, RichMessenger, rich
from tests.support import FakeReports, FakeWeather, TelegramHarness, override_settings, sample_weather


@final
class BotApi104Tests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg = TelegramHarness()
        self.callbacks = CallbackHandlers(BotDependencies(FakeWeather(sample_weather()), FakeReports()))

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        rich.reset()
        await self.tg.close()

    async def test_inline_subscription_hint_is_callback_scoped_and_acknowledged(self) -> None:
        await self.callbacks.handle_callback(self.tg.callback_update("sub|113.57,22.27", inline=True), self.tg.context(None))
        sent = self.tg.payloads("sendMessage")[-1]
        self.assertEqual(sent["ephemeral_message_parameters"], {"callback_query_id": "callback-1"})
        self.assertNotIn("chat_id", sent)
        self.assertNotIn("receiver_user_id", str(sent))
        self.assertTrue(self.tg.payloads("answerCallbackQuery"))
        self.assertFalse(self.tg.payloads("editMessageText"))

    async def test_old_server_falls_back_to_alert_without_disabling_group_ephemeral(self) -> None:
        self.tg.errors["sendMessage"] = (400, "ephemeral_message_parameters is not supported")
        await self.callbacks.handle_callback(self.tg.callback_update("sub|113.57,22.27", inline=True), self.tg.context(None))
        self.assertTrue(self.tg.payloads("answerCallbackQuery")[-1]["show_alert"])
        self.assertFalse(rich.supports(FEATURE_CALLBACK_EPHEMERAL))
        self.assertTrue(rich.supports(FEATURE_EPHEMERAL))
        self.assertEqual(len(self.tg.payloads("sendMessage")), 1)

    async def test_callback_ephemeral_respects_feature_switch(self) -> None:
        with override_settings(enable_ephemeral_messages=False):
            self.assertFalse(await RichMessenger().send_callback_ephemeral(self.tg.bot, "callback-1", "notice"))
            await self.callbacks.handle_callback(self.tg.callback_update("sub|113.57,22.27", inline=True), self.tg.context(None))
        self.assertFalse(self.tg.payloads("sendMessage"))
        self.assertTrue(self.tg.payloads("answerCallbackQuery")[-1]["show_alert"])

    def quoted_message(self, text: str = "@DomoWeatherBot", *, rich_texts: object = None, quote_text: str = "") -> Message:
        original = self.tg.message(text)
        return Message(
            original.message_id, original.date, original.chat, text=text, from_user=original.from_user,
            quote=TextQuote(quote_text, 0, api_kwargs={"rich_texts": rich_texts} if rich_texts is not None else None),
            reply_to_message=self.tg.message("上海"),
        )

    def test_guest_extracts_selected_rich_quote_and_prefers_explicit_query(self) -> None:
        quote: object = [[{"type": "bold", "text": "珠海"}, " 明天"]]
        self.assertEqual(extract_guest_request(self.quoted_message(rich_texts=quote), "DomoWeatherBot"), "珠海 明天")
        self.assertEqual(extract_guest_request(self.quoted_message("@DomoWeatherBot 北京", rich_texts=quote), "DomoWeatherBot"), "北京")
        self.assertEqual(extract_guest_request(self.quoted_message(quote_text="深圳"), "DomoWeatherBot"), "深圳")

    def test_quote_is_bounded_and_ignores_nontext_metadata(self) -> None:
        self.assertEqual(extract_guest_request(self.quoted_message(rich_texts=["城" * 81]), "DomoWeatherBot"), "")
        self.assertEqual(extract_guest_request(self.quoted_message(rich_texts=[{"type": "custom_emoji", "custom_emoji_id": "123"}]), "DomoWeatherBot"), "上海")
