"""Initialize the real PTB application and persistence with a local HTTP transport."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx
from telegram.ext import ApplicationBuilder, ExtBot, JobQueue, PicklePersistence
from telegram.request import HTTPXRequest

from core.contexts import BotContext, Data, context_types


def telegram_response(request: httpx.Request) -> httpx.Response:
    if not request.url.path.endswith("/getMe"):
        raise AssertionError(f"Unexpected Telegram endpoint: {request.url.path.rsplit('/', 1)[-1]}")
    return httpx.Response(200, json={
        "ok": True,
        "result": {"id": 123, "is_bot": True, "first_name": "Test"},
    })


class StartupPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def check_startup(self, *, existing: bool) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bot_data.pickle"
            bot_data: Data = {"keep": "bot state"}
            chat_data: Data = {"subs": ["珠海"], "daily_subs": ["北京"], "push_thread_id": 17}
            user_data: Data = {"keep": "user state"}
            if existing:
                seed = PicklePersistence[Data, Data, Data](filepath=path, context_types=context_types())
                await seed.update_bot_data(bot_data)
                await seed.update_chat_data(42, chat_data)
                await seed.update_user_data(42, user_data)
                await seed.flush()
            original = path.read_bytes() if existing else None

            # Reload from disk, rather than reusing the persistence object's cached data.
            persistence = PicklePersistence[Data, Data, Data](filepath=path, context_types=context_types())
            bot = ExtBot[int](
                "123:test-token",
                request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(telegram_response)}),
                get_updates_request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(telegram_response)}),
            )
            app = (
                ApplicationBuilder().bot(bot).context_types(context_types())
                .job_queue(JobQueue[BotContext]()).persistence(persistence).build()
            )
            try:
                await app.initialize()
                self.assertEqual(app.bot_data, bot_data if existing else {})
                self.assertEqual(dict(app.chat_data), {42: chat_data} if existing else {})
                self.assertEqual(dict(app.user_data), {42: user_data} if existing else {})
                context = BotContext(app, chat_id=43, user_id=43)
                self.assertEqual(context.chat_data, {})
                self.assertEqual(context.user_data, {})
                self.assertIs(context.application, app)
                if original is not None:
                    self.assertEqual(path.read_bytes(), original)
            finally:
                await app.shutdown()
                await bot.shutdown()

    async def test_startup_without_saved_state(self) -> None:
        await self.check_startup(existing=False)

    async def test_startup_restores_existing_dictionaries_and_subscriptions(self) -> None:
        await self.check_startup(existing=True)
