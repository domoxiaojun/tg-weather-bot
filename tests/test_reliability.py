"""Subscription, delivery, rain-window, cache and health regressions."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import json
import pickle
import re
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, Self, cast, override
from unittest.mock import AsyncMock, patch

from telegram import Update
from telegram.ext import PicklePersistence

from core.config import Settings
from core.contexts import Data, context_types
from core.handlers.callbacks import CallbackHandlers
from core.handlers.common import BotDependencies
from core.handlers.inline import InlineHandlers
from core.handlers.special_queries import SpecialQueryResult
from core.handlers.weather import WeatherHandlers
from core.handlers.subscriptions import SubscriptionHandlers, set_daily_time, set_rain_level
from core.scheduler import check_rain_alerts, check_weather_alerts, dispatch_daily_briefs, evaluate_rain
from domain.models import DailyForecast, HourlyForecast, MinutelyPrecipitation, WarningAlert, WeatherData
from domain.payloads import ObjectMap, as_object, as_objects, decode_json, text_value
from domain.subscriptions import add_subscription, get_subscription, list_subscriptions, new_subscription, subscriptions, validate_subscriptions
from services.chart_cache import chart_cache_key
from services.health import HealthMonitor, check_health, register_monitor, unregister_monitor
from services.llm import WeatherReportResult
from services.telegram_rich import FEATURE_EDIT, FEATURE_SEND, RichMessenger, paragraph, rich
from tests.support import FakeRedis, FakeReports, FakeWeather, TelegramHarness, override_settings, sample_weather
from utils.cache import CacheManager
from utils.persistence_backup import preserve_pre_migration_backup


class Clock(datetime):
    current: ClassVar[datetime] = datetime(2026, 11, 4, tzinfo=timezone.utc)

    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.current.timestamp(), tz)


def weather_at_clock() -> WeatherData:
    data = sample_weather()
    data.update_time = Clock.current
    return data


class RainWindowTests(unittest.TestCase):
    def test_zero_rain_unknown_heavy_and_distant_forecasts_do_not_alert(self) -> None:
        data = weather_at_clock()
        data.now_precip = 0
        with patch("core.scheduler.datetime", Clock):
            self.assertFalse(evaluate_rain(data, min_rate=0).will_rain)
            data.now_precip = None
            data.is_raining = True
            self.assertFalse(evaluate_rain(data, min_rate=8, allow_pop=False).will_rain)
            data.hourly = [HourlyForecast(time=Clock.current + timedelta(hours=5), temp=25, text="大雨", icon="307", precip=12, precip_kind="amount")]
            self.assertFalse(evaluate_rain(data, min_rate=0).will_rain)

    def test_hourly_amount_overlaps_window_but_expired_and_boundary_do_not(self) -> None:
        data = weather_at_clock()
        with patch("core.scheduler.datetime", Clock):
            for offset, expected in ((-15, True), (-61, False), (30, False), (29, True)):
                with self.subTest(offset=offset):
                    data.hourly = [HourlyForecast(time=Clock.current + timedelta(minutes=offset), temp=25, text="雨", icon="305", precip=1, precip_kind="amount")]
                    self.assertEqual(evaluate_rain(data, min_rate=0).will_rain, expected)

    def test_minutely_priority_timezone_and_probability_switch(self) -> None:
        data = weather_at_clock()
        data.now_precip = 0
        data.hourly = [HourlyForecast(time=Clock.current + timedelta(minutes=10), temp=25, text="雨", icon="305", precip=12, precip_kind="amount", pop=90)]
        data.minutely = [MinutelyPrecipitation(time=(Clock.current + timedelta(minutes=5)).astimezone(timezone(timedelta(hours=8))), precip=0, precip_kind="amount", interval_minutes=5)]
        with patch("core.scheduler.datetime", Clock):
            self.assertFalse(evaluate_rain(data, min_rate=0).will_rain)
            data.minutely[0].precip = 1
            self.assertTrue(evaluate_rain(data, min_rate=8, allow_pop=False).will_rain)
            data.minutely.clear()
            data.hourly[0].precip = 0
            self.assertFalse(evaluate_rain(data, min_pop=101).will_rain)
            self.assertTrue(evaluate_rain(data, min_pop=80).will_rain)
            self.assertFalse(evaluate_rain(data, min_rate=8, allow_pop=False).will_rain)


class MigrationTests(unittest.TestCase):
    def test_migration_is_idempotent_preserves_legacy_state_and_pickle_data(self) -> None:
        data: Data = {
            "subs": ["珠海"], "daily_subs": ["珠海"], "push_thread_id": 17,
            "sub_tz": {"珠海": "Asia/Shanghai"}, "rain_level": {"珠海": "heavy"},
            "daily_sub_times": {"珠海": "07:30"}, "rain_episode": {"珠海": True},
            "alert_seen": {"珠海": ["warning-1"]}, "daily_brief_last_sent": {"珠海": "2026-11-03"},
            "last_rain_alert": {"珠海": datetime(2026, 11, 3, 12)}, "unrelated": {"keep": 1},
        }
        original = pickle.dumps(data)
        validate_subscriptions(data)
        first = pickle.dumps(data)
        validate_subscriptions(data)
        self.assertEqual(pickle.dumps(data), first)
        records = list(subscriptions(data).values())
        self.assertEqual(len(records), 2)
        self.assertEqual({r["thread_id"] for r in records}, {17})
        rain_record = list_subscriptions(data, "rain")[0]
        daily_record = list_subscriptions(data, "daily")[0]
        self.assertTrue(rain_record["rain_episode"])
        self.assertEqual(rain_record["rain_level"], "heavy")
        self.assertEqual(daily_record["briefs"]["2026-11-03"]["status"], "sent")
        self.assertEqual(data["unrelated"], {"keep": 1})
        self.assertEqual(as_object(data["subscriptions_legacy_snapshot"])["subs"], ["珠海"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "data.pickle"
            _ = path.write_bytes(original)
            backup = preserve_pre_migration_backup(path)
            assert backup is not None
            _ = path.write_bytes(first)
            self.assertEqual(preserve_pre_migration_backup(path), backup)
            self.assertEqual(backup.read_bytes(), original)
        loaded = as_object(cast(object, pickle.loads(first)))
        validate_subscriptions(loaded)
        self.assertEqual(set(subscriptions(loaded)), set(subscriptions(data)))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg: TelegramHarness = TelegramHarness()
        self.stack: ExitStack = ExitStack()
        self.directory: TemporaryDirectory[str] = TemporaryDirectory()
        self.storage_path: Path = Path(self.directory.name) / "state.pickle"
        self.store: PicklePersistence[Data, Data, Data] = PicklePersistence(filepath=self.storage_path, context_types=context_types())

    @override
    async def asyncSetUp(self) -> None:
        Clock.current = datetime(2026, 11, 4, tzinfo=timezone.utc)
        _ = self.stack.enter_context(override_settings(
            enable_weather_plots=False, enable_rich_messages=False, rain_alert_quiet_hours="",
            enable_derived_event_alerts=False, enable_typhoon_alerts=False, enable_tide=False,
            daily_brief_catchup_hours=4.0,
        ))
        _ = cast(object, self.stack.enter_context(patch("core.scheduler.datetime", Clock)))
        _ = cast(object, self.stack.enter_context(patch("domain.models.datetime", Clock)))
        self.tg.app.persistence = self.store
        self.store.set_bot(self.tg.bot)
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        await self.tg.close()
        self.stack.close()
        self.directory.cleanup()
        rich.reset()

    async def test_quiet_hours_and_dry_episode_reset(self) -> None:
        data = self.tg.app.chat_data[42]
        record = new_subscription("rain", "珠海", timezone_name="Asia/Shanghai", thread_id=11)
        add_subscription(data, record)
        weather = weather_at_clock()
        weather.now_precip = 8
        service = FakeWeather(weather)
        Clock.current = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
        with override_settings(rain_alert_quiet_hours="22:00-07:00"):
            await check_rain_alerts(self.tg.context(), weather_service=service)
            self.assertFalse(record["rain_episode"])
            self.assertFalse(self.tg.payloads("sendMessage"))
            Clock.current += timedelta(hours=9)
            await check_rain_alerts(self.tg.context(), weather_service=service)
        self.assertTrue(record["rain_episode"])
        self.assertEqual(self.tg.payloads("sendMessage")[0]["message_thread_id"], 11)
        weather.now_precip = 0
        await check_rain_alerts(self.tg.context(), weather_service=service)
        self.assertFalse(record["rain_episode"])
        Clock.current += timedelta(hours=48)
        weather.now_precip = 8
        await check_rain_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(len(self.tg.payloads("sendMessage")), 2)

    async def test_fourth_red_alert_is_first_and_fallback_only_contains_its_warning(self) -> None:
        record = new_subscription("rain", "珠海", thread_id=9)
        add_subscription(self.tg.app.chat_data[42], record)
        weather = weather_at_clock()
        weather.alerts = [WarningAlert(title=f"警报{i}", type="rain", level="红色" if i == 4 else "蓝色", text=f"预警正文{i}", pub_time=Clock.current) for i in range(1, 5)]
        weather.alerts.append(WarningAlert(title="已过期红色预警", type="rain", level="红色", text="过期正文", pub_time=Clock.current - timedelta(days=1), expire_time=Clock.current))
        service = FakeWeather(weather)
        await check_weather_alerts(self.tg.context(), weather_service=service)
        sent = self.tg.payloads("sendMessage")
        self.assertEqual(len(sent), 4)
        self.assertIn("警报4", text_value(sent[0]["text"]))
        self.assertNotIn("警报1", text_value(sent[0]["text"]))
        self.assertTrue(all(p["message_thread_id"] == 9 for p in sent))
        weather.alerts[0].level = "橙色"
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(len(self.tg.payloads("sendMessage")), 5)

    async def test_warning_history_survives_partial_feeds_until_confirmed_clear(self) -> None:
        record = new_subscription("rain", "珠海")
        add_subscription(self.tg.app.chat_data[42], record)
        weather = weather_at_clock()
        service = FakeWeather(weather)
        alert = WarningAlert(title="暴雨", type="rain", level="红色", text="第一版", pub_time=Clock.current)
        weather.alerts = [alert]
        weather.observed_warning_feeds = {"qweather"}
        await check_weather_alerts(self.tg.context(), weather_service=service)
        original = list(record["alert_seen"])
        weather.alerts = []
        weather.source = "caiyun"
        weather.observed_warning_feeds = {"caiyun"}
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(record["alert_seen"], original)
        weather.alerts = [alert]
        weather.source = "qweather"
        weather.observed_warning_feeds = {"qweather"}
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(len(self.tg.payloads("sendMessage")), 1)
        weather.alerts = []
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(record["alert_seen"], [])
        weather.alerts = [alert]
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(len(self.tg.payloads("sendMessage")), 2)

    async def test_identical_revision_from_fallback_then_primary_is_sent_once(self) -> None:
        add_subscription(self.tg.app.chat_data[42], new_subscription("rain", "珠海"))
        weather = weather_at_clock()
        weather.alerts = [WarningAlert(title="暴雨", type="rain", level="红色", text="预警", pub_time=Clock.current)]
        weather.source = "caiyun"
        weather.observed_warning_feeds = {"caiyun"}
        service = FakeWeather(weather)
        await check_weather_alerts(self.tg.context(), weather_service=service)
        weather.source = "qweather"
        weather.observed_warning_feeds = {"qweather"}
        await check_weather_alerts(self.tg.context(), weather_service=service)
        self.assertEqual(len(self.tg.payloads("sendMessage")), 1)

    async def test_failed_deliveries_degrade_health_and_continue_to_next_chat(self) -> None:
        weather = weather_at_clock()
        weather.now_precip = 8
        weather.alerts = [WarningAlert(title="暴雨", type="rain", level="红色", text="预警", pub_time=Clock.current)]
        service = FakeWeather(weather)
        for chat_id in (42, 43):
            add_subscription(self.tg.app.chat_data[chat_id], new_subscription("rain", "珠海"))
        for name, check in (("weather-alerts", check_weather_alerts), ("rain-alerts", check_rain_alerts)):
            monitor = HealthMonitor()
            monitor.register(name, 60)
            register_monitor(self.tg.app, monitor)
            self.addCleanup(unregister_monitor, self.tg.app)
            self.tg.errors["sendMessage"] = (500, "Internal Server Error")
            self.tg.once_errors.add("sendMessage")
            self.tg.calls.clear()
            monitor.begin(name)
            await check(self.tg.context(), weather_service=service)
            monitor.finish(name)
            self.assertEqual(monitor.snapshot()["status"], "degraded")
            self.assertEqual(monitor.jobs[name].error, "delivery_failed")
            self.assertIsNone(monitor.jobs[name].succeeded)
            self.assertEqual([p["chat_id"] for p in self.tg.payloads("sendMessage")], [42, 43])
            self.tg.calls.clear()
            monitor.begin(name)
            await check(self.tg.context(), weather_service=service)
            monitor.finish(name)
            self.assertEqual(monitor.snapshot()["status"], "ok")
            self.assertEqual([p["chat_id"] for p in self.tg.payloads("sendMessage")], [42])

    async def test_decimal_rain_title_is_escaped_for_text_and_photo_caption(self) -> None:
        record = new_subscription("rain", "珠海")
        add_subscription(self.tg.app.chat_data[42], record)
        weather = weather_at_clock()
        weather.now_precip = 1.5
        await check_rain_alerts(self.tg.context(), weather_service=FakeWeather(weather))
        self.assertIn(r"1\.5mm/h", text_value(self.tg.payloads("sendMessage")[0]["text"]))
        record["rain_episode"] = False
        record["last_rain_alert"] = None
        with override_settings(enable_weather_plots=True), patch("core.scheduler.get_cached_chart_file_id", new=AsyncMock(return_value="file-id")):
            await check_rain_alerts(self.tg.context(), weather_service=FakeWeather(weather))
        self.assertIn(r"1\.5mm/h", text_value(self.tg.payloads("sendPhoto")[0]["caption"]))

    async def test_stable_ids_deleted_buttons_and_topic_isolation(self) -> None:
        service = FakeWeather(weather_at_clock())
        deps = BotDependencies(service, FakeReports())
        handler = SubscriptionHandlers(deps)
        for kind, thread in (("rain", 11), ("daily", 22)):
            await handler.subscribe_location(Update(1, message=self.tg.message(thread_id=thread)), self.tg.context(), "珠海", "rain" if kind == "rain" else "daily")
        rain_record = list_subscriptions(self.tg.app.chat_data[42], "rain")[0]
        daily_record = list_subscriptions(self.tg.app.chat_data[42], "daily")[0]
        self.assertEqual((rain_record["thread_id"], daily_record["thread_id"]), (11, 22))
        await CallbackHandlers(deps).handle_callback(self.tg.callback_update("lvl|0|heavy"), self.tg.context())
        self.assertEqual(rain_record["rain_level"], "normal")
        old_id = rain_record["id"]
        await CallbackHandlers(deps).handle_callback(self.tg.callback_update(f"unsub2|rain|{old_id}"), self.tg.context())
        await handler.subscribe_location(Update(1, message=self.tg.message(thread_id=33)), self.tg.context(), "珠海", "rain")
        new_record = list_subscriptions(self.tg.app.chat_data[42], "rain")[0]
        self.assertNotEqual(old_id, new_record["id"])
        self.assertIsNone(set_rain_level(self.tg.app.chat_data[42], old_id, "heavy"))
        self.assertEqual(new_record["rain_level"], "normal")
        await handler.subscribe_location(Update(1, message=self.tg.message(thread_id=44)), self.tg.context(), "珠海", "rain")
        self.assertEqual(len(list_subscriptions(self.tg.app.chat_data[42], "rain")), 1)
        self.assertEqual(daily_record["thread_id"], 22)

    async def test_failed_brief_retries_delivery_only_and_survives_restart(self) -> None:
        record = new_subscription("daily", "珠海", thread_id=23)
        add_subscription(self.tg.app.chat_data[42], record)
        reports = FakeReports(WeatherReportResult(False, error="report_incomplete"))
        weather = FakeWeather(weather_at_clock())
        self.tg.errors["sendMessage"] = (500, "delivery unavailable")
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(record["briefs"]["2026-11-04"]["status"], "pending")
        self.assertEqual(reports.calls, 1)
        self.tg.errors.clear()
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(record["briefs"]["2026-11-04"]["status"], "failed_reported")
        self.assertEqual(reports.calls, 1)
        sent = self.tg.payloads("sendMessage")[-1]
        self.assertEqual(sent["message_thread_id"], 23)
        self.assertIn("AI 输出未完成", text_value(sent["text"]))
        reloaded = PicklePersistence[Data, Data, Data](filepath=self.storage_path, context_types=context_types())
        loaded = (await reloaded.get_chat_data())[42]
        validate_subscriptions(loaded)
        self.tg.app.chat_data[42].clear()
        self.tg.app.chat_data[42].update(loaded)
        before = len(self.tg.calls)
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(len(self.tg.calls), before)
        self.assertEqual(reports.calls, 1)

    async def test_successful_brief_is_not_repeated_after_restart(self) -> None:
        record = new_subscription("daily", "珠海", thread_id=17)
        add_subscription(self.tg.app.chat_data[42], record)
        reports = FakeReports()
        weather = FakeWeather(weather_at_clock())
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(record["briefs"]["2026-11-04"]["status"], "sent")
        reloaded = PicklePersistence[Data, Data, Data](filepath=self.storage_path, context_types=context_types())
        loaded = (await reloaded.get_chat_data())[42]
        validate_subscriptions(loaded)
        self.tg.app.chat_data[42].clear()
        self.tg.app.chat_data[42].update(loaded)
        before = len(self.tg.calls)
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(len(self.tg.calls), before)
        self.assertEqual(reports.calls, 1)

    async def test_weather_failure_is_sanitized_and_delivery_expiry_does_not_regenerate(self) -> None:
        record = new_subscription("daily", "珠海")
        add_subscription(self.tg.app.chat_data[42], record)
        weather = FakeWeather(None)
        weather.error = RuntimeError("credential=must-never-appear provider-response")
        reports = FakeReports()
        self.tg.errors["sendMessage"] = (500, "offline")
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        body = record["briefs"]["2026-11-04"]["text"]
        self.assertIn("天气数据", body)
        self.assertNotIn("credential", body)
        self.assertNotIn("provider-response", body)
        Clock.current += timedelta(hours=5)
        before = len(self.tg.calls)
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(len(self.tg.calls), before)
        self.assertEqual(reports.calls, 0)

    async def test_midnight_catchup_and_blocked_chat_cleanup(self) -> None:
        record = new_subscription("daily", "珠海", timezone_name="UTC")
        add_subscription(self.tg.app.chat_data[42], record)
        _ = set_daily_time(self.tg.app.chat_data[42], record["id"], "23:59")
        Clock.current = datetime(2026, 11, 5, 0, 1, tzinfo=timezone.utc)
        reports = FakeReports()
        weather = FakeWeather(weather_at_clock())
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(record["briefs"]["2026-11-04"]["status"], "sent")
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(reports.calls, 1)
        Clock.current = datetime(2026, 11, 5, 23, 59, tzinfo=timezone.utc)
        self.tg.errors["sendMessage"] = (403, "bot was blocked by the user")
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertIsNone(get_subscription(self.tg.app.chat_data[42], "daily", record["id"]))

    async def test_persistence_failure_defers_delivery_without_regeneration(self) -> None:
        record = new_subscription("daily", "珠海")
        add_subscription(self.tg.app.chat_data[42], record)
        reports = FakeReports(WeatherReportResult(False, error="report_empty"))
        weather = FakeWeather(weather_at_clock())
        with patch.object(PicklePersistence, "flush", new=AsyncMock(side_effect=OSError("disk full"))):
            await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertFalse(self.tg.payloads("sendMessage"))
        await dispatch_daily_briefs(self.tg.context(), weather_service=weather, llm_service=reports)
        self.assertEqual(reports.calls, 1)
        self.assertEqual(record["briefs"]["2026-11-04"]["status"], "failed_reported")

    async def test_forum_weather_card_and_errors_target_original_topic(self) -> None:
        weather = FakeWeather(sample_weather())
        handler = WeatherHandlers(BotDependencies(weather, FakeReports()))
        update = Update(1, message=self.tg.message(chat_id=-10001, thread_id=17))
        context = self.tg.context(-10001)
        for enabled in (True, False):
            weather.weather = sample_weather()
            with override_settings(enable_rich_messages=enabled):
                await handler.send_weather(update, context, "珠海")
                card = self.tg.payloads("sendRichMessage" if enabled else "sendMessage")[-1]
                self.assertEqual(card["message_thread_id"], 17)
                self.assertEqual("rich_message" in card, enabled)
                weather.weather = None
                await handler.send_weather(update, context, "珠海")
                self.assertEqual(self.tg.payloads("sendMessage")[-1]["message_thread_id"], 17)

    async def test_inline_city_only_appends_fresh_explicit_previews(self) -> None:
        handler = InlineHandlers(BotDependencies(FakeWeather(sample_weather()), FakeReports()))
        payload = SpecialQueryResult("专题结果", "预览", [paragraph("预览")], "预览")

        async def query(text: str) -> list[str]:
            await handler.handle_inline_query(self.tg.inline_update(text), self.tg.context(None))
            results = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])
            return [str(item["title"]) for item in results]

        with override_settings(enable_tide=True, enable_typhoon_alerts=True), patch(
            "core.handlers.inline.resolve_tide", return_value=payload,
        ) as tide, patch("core.handlers.inline.resolve_typhoon", return_value=payload) as typhoon, patch(
            "core.handlers.inline.monotonic", return_value=100,
        ) as clock:
            self.assertNotIn(payload.title, await query("珠海"))
            _ = tide.assert_not_awaited()
            _ = typhoon.assert_not_awaited()
            _ = await query("潮汐 珠海")
            _ = await query("台风 珠海")
            self.assertEqual((await query("珠海")).count(payload.title), 2)
            self.assertNotIn(payload.title, await query("北京"))
            clock.return_value = 131
            self.assertEqual((await query("珠海")).count(payload.title), 1)
            clock.return_value = 161
            self.assertNotIn(payload.title, await query("珠海"))
            _ = tide.assert_awaited_once()
            _ = typhoon.assert_awaited_once()

    async def test_inline_exact_date_quantity_and_absent_date(self) -> None:
        weather = weather_at_clock()
        weather.daily = [DailyForecast(date=Clock.current + timedelta(days=i), temp_min=i, temp_max=i + 10, text_day="晴", icon_day="100", text_night="晴", icon_night="150") for i in range(7)]
        handler = InlineHandlers(BotDependencies(FakeWeather(weather), FakeReports()))
        for query, expected in (("珠海 明天", ["11-05"]), ("珠海 3-5", ["11-06", "11-07", "11-08"]), ("珠海 daily 2", ["11-04", "11-05"])):
            await handler.handle_inline_query(self.tg.inline_update(query), self.tg.context(None))
            result = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])[0]
            serialized = json.dumps(result, ensure_ascii=False).replace("\\", "")
            for day in expected:
                self.assertIn(day, serialized)
            # No extra day can silently broaden the requested first result.
            body = text_value(as_object(result["input_message_content"])["message_text"]).replace("\\", "")
            shown_dates = re.findall(r"🗓 \*(11-\d{2})", body)
            self.assertEqual(shown_dates, expected)
            self.assertIn("按你指定", text_value(result["description"]))
        weather.daily = weather.daily[2:]
        await handler.handle_inline_query(self.tg.inline_update("珠海 明天"), self.tg.context(None))
        first = as_objects(self.tg.payloads("answerInlineQuery")[-1]["results"])[0]
        self.assertIn("暂无", json.dumps(first, ensure_ascii=False))

    async def test_rich_no_change_does_not_disable_capability(self) -> None:
        with override_settings(enable_rich_messages=True):
            messenger = RichMessenger()
            self.tg.errors["editMessageText"] = (400, "Message is not modified")
            self.assertTrue(await messenger.edit_rich(self.tg.bot, chat_id=42, message_id=1, html="same"))
            for _ in range(4):
                self.tg.errors["editMessageText"] = (400, "chat not found")
                self.assertFalse(await messenger.edit_rich(self.tg.bot, chat_id=42, message_id=1, html="same"))
            self.assertTrue(messenger.supports(FEATURE_EDIT))

    async def test_explicit_unsupported_protocol_disables_only_its_surface(self) -> None:
        with override_settings(enable_rich_messages=True):
            messenger = RichMessenger()
            self.tg.errors["editMessageText"] = (400, "rich_message is not supported")
            self.assertFalse(await messenger.edit_rich(self.tg.bot, chat_id=42, message_id=1, html="text"))
            self.assertFalse(messenger.supports(FEATURE_EDIT))
            self.assertTrue(messenger.supports(FEATURE_SEND))
            calls = len(self.tg.calls)
            self.assertFalse(await messenger.edit_rich(self.tg.bot, chat_id=42, message_id=1, html="text"))
            self.assertEqual(len(self.tg.calls), calls)


class CacheHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_redis_write_and_delete_remove_old_memory_copies(self) -> None:
        for action in ("set", "delete"):
            with self.subTest(action=action):
                cache = CacheManager()
                redis = FakeRedis()
                redis.fail = True
                cache.redis = redis
                await cache.set("key", "old", ttl=60)
                redis.fail = False
                cache.redis = redis
                if action == "set":
                    await cache.set("key", "new", ttl=60)
                else:
                    await cache.delete("key")
                redis.fail = True
                self.assertIsNone(await cache.get("key"))
                await cache.close()

    async def test_redis_backfill_cannot_overwrite_a_concurrent_value(self) -> None:
        cache = CacheManager()
        redis = FakeRedis()
        redis.fail = True
        cache.redis = redis
        await cache.set("key", "old", ttl=60)
        redis.fail = False
        redis.race_value = json.dumps("new")
        cache.redis = redis
        self.assertEqual(await cache.get("key"), "new")
        self.assertEqual(decode_json(redis.values["key"]), "new")
        self.assertEqual(redis.conditionals[-1], True)
        await cache.close()

    def test_daily_chart_cache_changes_with_rain_and_snow(self) -> None:
        data = weather_at_clock()
        data.daily = [DailyForecast(date=Clock.current, temp_min=0, temp_max=5, text_day="晴", icon_day="100", text_night="晴", icon_night="150", precip=0)]
        first = chart_cache_key(data, "daily")
        data.daily[0].text_night = "小雪"
        self.assertNotEqual(first, chart_cache_key(data, "daily"))
        second = chart_cache_key(data, "daily")
        data.daily[0].precip = 0.2
        self.assertNotEqual(second, chart_cache_key(data, "daily"))

    def test_webhook_secret_validation_and_polling(self) -> None:
        base: ObjectMap = {"bot_token": "123:test", "qweather_api_key": "test", "qweather_auth_mode": "api_key", "bot_mode": "webhook", "webhook_url": "https://example.org"}
        for secret in (None, "", "with space", " leading", "trailing ", "汉字", "x" * 257):
            with self.subTest(secret=secret), self.assertRaises(ValueError):
                _ = Settings.model_validate({**base, "webhook_secret": secret})
        self.assertEqual(Settings.model_validate({**base, "webhook_secret": "valid_A-1"}).webhook_secret, "valid_A-1")
        for url in ("http://example.org", "https://", "https://user:password@example.org", "https://example.org?token=x", "https://example.org:99999"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                _ = Settings.model_validate({**base, "webhook_url": url, "webhook_secret": "valid_A-1"})
        self.assertEqual(Settings.model_validate({**base, "bot_mode": "polling", "webhook_secret": None}).bot_mode, "polling")

    async def test_heartbeat_expiry_stalled_jobs_and_provider_degradation(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "health.json"
            monitor = HealthMonitor(path)
            monitor.register("rain", 60)
            await monitor.start()
            self.assertEqual(check_health(path)[0], True)
            snapshot = as_object(decode_json(path.read_text()))
            stamp = snapshot["heartbeat"]
            assert isinstance(stamp, (int, float))
            self.assertFalse(check_health(path, now=stamp + 91)[0])
            monitor.begin("rain")
            monitor.progress("rain", "weather_unavailable")
            monitor.finish("rain")
            monitor.write()
            self.assertEqual(check_health(path), (True, "degraded"))
            self.assertEqual(monitor.snapshot(now=stamp + 301)["status"], "unhealthy")
            monitor.begin("rain")
            monitor.finish("rain")
            self.assertEqual(monitor.snapshot()["status"], "ok")
            await monitor.stop()
            self.assertFalse(check_health(path)[0])
