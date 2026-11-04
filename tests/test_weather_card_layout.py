from typing import override
import json
import os
import re
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import AsyncMock, patch

_ = os.environ.setdefault("BOT_TOKEN", "test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-qweather-key")

from telegram import Chat, InputFile, Message
from domain.payloads import ObjectMap, as_object, as_objects, as_list, is_object, is_list, text_value, decode_json
from core.handlers.common import BotDependencies
from core.handlers.weather import WeatherHandlers
from tests.support import FakeWeather, FakeReports, TelegramHarness, await_arguments

from core.handlers.callbacks import CallbackHandlers
from core.handlers.messages import edit_weather_view, send_weather_view
from domain.models import (
    AirQuality,
    DailyForecast,
    HistoricalDaySummary,
    LifeIndex,
    WarningAlert,
    WeatherData,
)
from services.chart_cache import PreparedChart, remember_chart_file_id
from services.telegram_rich import rich
from utils.formatter import INDICES_EMOJI, format_weather_response
from core.scheduler import derived_events
from utils.rich_formatter import (
    build_alert_push_blocks,
    build_event_push_blocks,
    build_indices_blocks,
    build_rain_alert_blocks,
    build_realtime_blocks,
    build_report_blocks,
    build_weather_blocks,
    uv_level_text,
)
from utils.weather_icons import UI_ICON_CODES, set_custom_emoji_map_for_tests


INDEX_NAMES = {
    "1": "运动指数",
    "2": "洗车指数",
    "3": "穿衣指数",
    "4": "钓鱼指数",
    "5": "紫外线指数",
    "6": "旅游指数",
    "7": "过敏指数",
    "8": "舒适度指数",
    "9": "感冒指数",
    "10": "空气污染扩散条件指数",
    "11": "空调开启指数",
    "12": "太阳镜指数",
    "13": "化妆指数",
    "14": "晾晒指数",
    "15": "交通指数",
    "16": "防晒指数",
}


def make_weather(index_count: int = 16) -> WeatherData:
    stamp = datetime(2026, 7, 27, 20, 19)
    indices = [
        LifeIndex(
            type=type_id,
            name=name,
            category="不宜" if type_id == "2" else "热" if type_id == "3" else f"等级{type_id}",
            date=stamp,
        )
        for type_id, name in list(INDEX_NAMES.items())[:index_count]
    ]
    return WeatherData(
        location_name="潮安, 广东省",
        coords="116.68,23.46",
        update_time=stamp,
        now_temp=25,
        now_text="阴",
        now_icon="104",
        now_wind_dir="东风",
        now_wind_scale="3",
        now_wind_speed=12,
        now_humidity=90,
        now_precip=0,
        now_precip_kind="amount",
        now_vis=30,
        now_pressure=1002,
        now_cloud=91,
        daily=[
            DailyForecast(
                date=stamp,
                temp_min=24,
                temp_max=29,
                text_day="中雨",
                icon_day="306",
                text_night="暴雨",
                icon_night="310",
                humidity=94,
                vis=14,
                precip=9.5,
                precip_kind="amount",
            )
        ],
        alerts=[
            WarningAlert(
                title="暴雨防御提醒",
                type="Rainstorm",
                level="橙色",
                text="请注意防范强降雨。",
                pub_time=stamp,
                source="QWeather",
            )
        ],
        indices=indices,
        air_quality=AirQuality(aqi=18, category="优"),
    )


def plain_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if is_list(value):
        return "".join(plain_text(item) for item in value)
    if is_object(value):
        if value.get("type") == "custom_emoji":
            return text_value(value.get("alternative_text"))
        return plain_text(value.get("text", ""))
    return ""


def table_text(block: ObjectMap) -> list[list[str]]:
    return [
        [plain_text(cell.get("text", "")) for cell in as_objects(row)]
        for row in as_list(block.get("cells"))
    ]


def _flatten_block_text(block: ObjectMap) -> str:
    """Include custom_emoji alternative_text so layout asserts stay stable."""
    def walk(value: object) -> str:
        if isinstance(value, str):
            return value
        if is_list(value):
            return "".join(walk(item) for item in value)
        if is_object(value):
            if value.get("type") == "custom_emoji":
                return text_value(value.get("alternative_text"))
            parts = [walk(value.get("text", "")), walk(value.get("summary", ""))]
            if value.get("type") == "table":
                for row in as_list(value.get("cells")):
                    for cell in as_objects(row):
                        parts.append(walk(cell.get("text", "")))
            for nested in as_objects(value.get("blocks")):
                parts.append(walk(nested))
            return "".join(parts)
        return ""

    return walk(block)


class WeatherCardLayoutTests(unittest.TestCase):
    def test_default_card_orders_details_indices_then_air(self):
        blocks = build_realtime_blocks(make_weather())
        all_text = "\n".join(_flatten_block_text(block) for block in blocks)
        self.assertNotIn("今日详情", all_text)
        self.assertEqual(all_text.count("潮安, 广东省"), 1)

        extra_index = next(
            index
            for index, block in enumerate(blocks)
            if block.get("type") == "details" and "更多气象参数" in _flatten_block_text(block)
        )
        index_details = next(
            index
            for index, block in enumerate(blocks)
            if block.get("type") == "details" and "生活指数" in _flatten_block_text(block)
        )
        air_index = next(
            index
            for index, block in enumerate(blocks)
            if block.get("type") == "details" and "空气质量" in _flatten_block_text(block)
        )
        self.assertLess(extra_index, index_details)
        self.assertLess(index_details, air_index)
        # Collapsed by default (same pattern as air quality).
        self.assertFalse(blocks[index_details].get("is_open"))
        self.assertFalse(blocks[extra_index].get("is_open"))

        # Exactly one visible table before the folds — the core stats table.
        tables_before_folds = [
            block for block in blocks[:extra_index] if block.get("type") == "table"
        ]
        self.assertEqual(len(tables_before_folds), 1)
        core_labels = [row[0] for row in table_text(tables_before_folds[0])]
        self.assertLessEqual(len(core_labels), 8)
        # Ordering is the point: 冷热 → 概貌 → 体感 → 带伞. Compare the words
        # only; the leading icon is a custom emoji whose fallback may change.
        words = [label.split(" ", 1)[-1] for label in core_labels]
        self.assertEqual(words, ["气温", "日间/夜间", "湿度", "风况", "降水"])
        # Secondary readings must not stay on the core table.
        for label in ("云量", "能见度", "气压", "当前降水", "月相", "日均温"):
            self.assertFalse(
                any(label in text for text in core_labels), f"{label} 不应留在主表"
            )
        extra_labels = [
            row[0]
            for nested in as_objects(blocks[extra_index].get("blocks"))
            if nested.get("type") == "table"
            for row in table_text(nested)
        ]
        for label in ("当前降水", "云量", "能见度", "气压"):
            self.assertTrue(any(label in text for text in extra_labels), label)

        # Life indices: collapsed details wrapping a two-column table.
        index_table = next(
            nested
            for nested in as_objects(blocks[index_details].get("blocks"))
            if nested.get("type") == "table"
        )
        index_rows = table_text(index_table)
        self.assertEqual(len(index_rows), 8)
        self.assertEqual(index_rows[0][0], "🚗 洗车：不宜")
        self.assertEqual(index_rows[0][1], "👕 穿衣：热")
        self.assertNotIn("指数：", index_rows[0][0])

    def test_uv_value_carries_a_level_word(self):
        weather = make_weather()
        weather.daily[0].uv_index = "11"
        weather.daily[0].sunrise = "05:52"
        weather.daily[0].sunset = "19:50"
        weather.yesterday = HistoricalDaySummary(
            date=datetime(2026, 7, 26), temp_max=28, temp_min=23
        )
        blocks = build_realtime_blocks(weather)
        core_table = next(block for block in blocks if block.get("type") == "table")
        labels = [row[0].split(" ", 1)[-1] for row in table_text(core_table)]
        rows = {row[0].split(" ", 1)[-1]: row[1] for row in table_text(core_table)}
        self.assertEqual(rows["紫外线"], "11 极强")
        self.assertEqual(rows["日出/日落"], "05:52 / 19:50")
        # Trend is the first always-visible comparison row.
        self.assertEqual(labels[0], "比昨天")
        self.assertLess(labels.index("降水"), labels.index("紫外线"))
        self.assertLess(labels.index("紫外线"), labels.index("日出/日落"))
        self.assertEqual(uv_level_text(3), "3 中等")
        self.assertEqual(uv_level_text(0), "0 弱")

    def test_odd_index_count_last_line_has_one_entry(self):
        blocks = build_realtime_blocks(make_weather(index_count=15))
        index_details = next(
            block
            for block in blocks
            if block.get("type") == "details" and "生活指数" in _flatten_block_text(block)
        )
        index_table = next(
            nested
            for nested in as_objects(index_details.get("blocks"))
            if nested.get("type") == "table"
        )
        rows = table_text(index_table)
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[-1][1], "")

    def test_alert_summary_is_bold_without_marked_background(self):
        blocks = build_realtime_blocks(make_weather())
        alert = next(
            block
            for block in blocks
            if block.get("type") == "details" and "暴雨防御提醒" in _flatten_block_text(block)
        )
        summary = as_objects(alert["summary"])
        self.assertTrue(any(is_object(part) and part.get("type") == "bold" for part in summary))
        self.assertFalse(any(is_object(part) and part.get("type") == "marked" for part in summary))

    def test_indices_view_uses_two_column_table(self):
        blocks = build_indices_blocks(make_weather())
        # Dedicated indices view stays expanded (not collapsed details).
        self.assertFalse(
            any(
                block.get("type") == "details" and "生活指数" in _flatten_block_text(block)
                for block in blocks
            )
        )
        index_table = next(block for block in blocks if block.get("type") == "table")
        rows = table_text(index_table)
        self.assertEqual(rows[0], ["🚗 洗车：不宜", "👕 穿衣：热"])
        self.assertEqual(len(rows), 8)

    def test_report_section_titles_use_weather_custom_emoji(self):
        set_custom_emoji_map_for_tests({"104": "id-104", "1003": "id-1003", "305": "id-305"})
        try:
            html = (
                "🟡 <b>预警</b>\n"
                + "注意暴雨。\n"
                + "☀️ <b>现在</b>\n"
                + "阴天。\n"
                + "⏱️ <b>接下来</b>\n"
                + "稍后有雨。\n"
            )
            weather = make_weather()
            weather.now_icon = "104"
            blocks = build_report_blocks(
                html, title=f"🤖 {weather.location_name} 天气日报", weather=weather
            )
            title = as_objects(blocks[0]["text"])
            self.assertIsInstance(title, list)
            self.assertEqual(title[0]["type"], "custom_emoji")
            self.assertEqual(title[0]["custom_emoji_id"], "id-104")

            def first_emoji(block: ObjectMap) -> ObjectMap:
                text = as_list(block.get("text"))
                return as_object(text[0]) if text else {}

            alert_line = next(
                b for b in blocks if b.get("type") == "paragraph" and first_emoji(b)
                and "预警" in _flatten_block_text(b)
            )
            self.assertEqual(first_emoji(alert_line)["custom_emoji_id"], "id-1003")
            now_line = next(
                b for b in blocks if b.get("type") == "paragraph" and "现在" in _flatten_block_text(b)
            )
            self.assertEqual(first_emoji(now_line)["custom_emoji_id"], "id-104")
            next_line = next(
                b for b in blocks if b.get("type") == "paragraph" and "接下来" in _flatten_block_text(b)
            )
            self.assertEqual(first_emoji(next_line)["custom_emoji_id"], "id-305")
        finally:
            set_custom_emoji_map_for_tests(None)

    def test_core_table_labels_are_all_custom_emoji(self):
        """Row labels must come from the uploaded QWeather pack, not system emoji."""
        set_custom_emoji_map_for_tests(
            {
                code: f"id-{code}"
                for code in {*UI_ICON_CODES.values(), "100", "101", "150", "151", "306", "310"}
            }
        )
        try:
            weather = make_weather()
            weather.daily[0].uv_index = "11"
            weather.daily[0].sunrise = "05:52"
            weather.daily[0].sunset = "19:50"
            blocks = build_realtime_blocks(weather)
            core_table = next(block for block in blocks if block.get("type") == "table")
            for raw_row in as_list(core_table["cells"]):
                row = as_objects(raw_row)
                label = as_list(row[0].get("text"))
                self.assertIsInstance(label, list, f"标签必须是 RichText 段: {label}")
                self.assertEqual(
                    as_object(label[0]).get("type"),
                    "custom_emoji",
                    f"标签首段必须是 custom emoji: {label}",
                )
                for segment in label:
                    if is_object(segment):
                        continue
                    self.assertRegex(
                        text_value(segment), r"^[ 　\w一-鿿/·]+$", f"标签混入系统 emoji: {segment}"
                    )

            extra = next(
                block
                for block in blocks
                if block.get("type") == "details" and "更多气象参数" in _flatten_block_text(block)
            )
            self.assertTrue(text_value(as_list(extra["summary"])[0]).startswith("🔆 更多气象参数"))
            # Summary icons stay before text in the normal text flow, even
            # when the custom-emoji pack is enabled for the card body.
            for block in blocks:
                if block.get("type") != "details":
                    continue
                summary = as_list(block["summary"])
                self.assertIsInstance(summary[0], str)
                self.assertFalse(any(
                    is_object(part) and part.get("type") == "custom_emoji"
                    for part in summary
                ))
        finally:
            set_custom_emoji_map_for_tests(None)

    def test_report_tail_sections_collapse_and_footer_stays_outside(self):
        html = (
            "☀️ <b>现在</b>\n"
            + "36°C 多云。\n"
            + "⏱️ <b>接下来</b>\n"
            + "80 分钟后有小雨。\n"
            + "📅 <b>未来几天</b>\n"
            + "周三转雨。\n"
            + "👕 <b>建议</b>\n"
            + "薄长袖 · 带伞\n"
            + "🤖 Generated by test-model\n"
        )
        blocks = build_report_blocks(html, collapse_tail=True)
        fold = next(block for block in blocks if block.get("type") == "details")
        self.assertEqual(as_list(fold["summary"])[0], "🔭 ")
        fold_text = _flatten_block_text(fold)
        self.assertIn("未来几天", fold_text)
        self.assertIn("建议", fold_text)
        self.assertIn("薄长袖", fold_text)
        self.assertFalse(fold.get("is_open"))

        above = "\n".join(
            _flatten_block_text(block)
            for block in blocks
            if block.get("type") not in ("details", "footer")
        )
        self.assertIn("现在", above)
        self.assertIn("接下来", above)
        self.assertNotIn("周三转雨", above)
        self.assertNotIn("薄长袖", above)

        # Attribution belongs at the very bottom, never inside the fold.
        self.assertEqual(blocks[-1].get("type"), "footer")
        self.assertNotIn("Generated by", fold_text)

    def test_report_without_collapse_tail_keeps_every_line_visible(self):
        html = "📅 <b>未来几天</b>\n周三转雨。\n"
        blocks = build_report_blocks(html)
        self.assertFalse(any(block.get("type") == "details" for block in blocks))

    def test_air_quality_table_has_three_columns_no_description(self):
        weather = make_weather()
        assert weather.air_quality is not None
        weather.air_quality.pm2p5 = 12
        weather.air_quality.pm10 = 20
        blocks = build_realtime_blocks(weather)
        air = next(
            block
            for block in blocks
            if block.get("type") == "details" and "空气质量" in _flatten_block_text(block)
        )
        aq_table = next(
            nested for nested in as_objects(air.get("blocks")) if nested.get("type") == "table"
        )
        rows = table_text(aq_table)
        self.assertEqual(rows[0], ["污染物", "浓度", "分项指数"])
        self.assertEqual(len(rows[1]), 3)
        joined = "\n".join(" ".join(row) for row in rows)
        self.assertNotIn("细颗粒物", joined)
        self.assertNotIn("说明", joined)

    def test_plain_fallback_keeps_indices_before_air(self):
        text = format_weather_response(make_weather())
        self.assertNotIn("今日详情", text)
        self.assertEqual(text.count("潮安, 广东省"), 1)
        self.assertLess(text.index("💡 *生活指数*"), text.index("空气"))
        self.assertIn("🚗 洗车：不宜", text)
        self.assertIn("👕 穿衣：热", text)
        self.assertNotIn("洗车指数：", text)


class RichSystemEmojiTests(unittest.TestCase):
    """Body chrome uses the uploaded QWeather pack; folds use text emoji.

    A handful of concepts genuinely have no weather glyph (高潮/低潮 need two
    distinguishable arrows; 位置/时间/路径/生活指数 have no counterpart at all),
    so they stay on system emoji by design and are listed here explicitly.
    """

    # Chrome with no weather-icon counterpart. 生活指数 entries (🚗 洗车、
    # 👕 穿衣、…) are content, not chrome, and the pack has no 洗车/穿衣 glyph,
    # so INDICES_EMOJI is whitelisted wholesale.
    ALLOWED: set[str] = {
        "🔺", "🔻", "➡️", "📍", "🕐", "🧭", "💡", "⏳", "👋", "📭", "✍️", "🤖", "ℹ️",
        *INDICES_EMOJI.values(),
    }
    EMOJI_RE: re.Pattern[str] = re.compile(
        r"[\U0001F300-\U0001FAFF☀-➿⬀-⯿⏰-⏺]️?"
    )

    @override
    def setUp(self):
        # Pretend the whole QWeather pack is uploaded, so anything still
        # rendering as a literal emoji is genuinely chrome we chose to leave.
        semantics = decode_json(
            Path("resources/weather_icon_semantics.json").read_text(encoding="utf-8")
        )
        set_custom_emoji_map_for_tests(
            {code: f"id-{code}" for code in as_object(as_object(semantics)["icons"])}
        )

    @override
    def tearDown(self):
        set_custom_emoji_map_for_tests(None)

    def system_emoji_in(self, blocks: object) -> set[str]:
        """Literal emoji left in block text, ignoring custom_emoji fallbacks."""
        found: set[str] = set()

        def walk(value: object) -> None:
            if isinstance(value, str):
                found.update(self.EMOJI_RE.findall(value))
            elif is_list(value):
                for item in value:
                    walk(item)
            elif is_object(value):
                if value.get("type") == "custom_emoji":
                    return  # alternative_text is the fallback, not chrome
                for key in ("text", "summary", "caption", "credit"):
                    if key == "summary" and value.get("type") == "details":
                        # Native disclosure arrows share the summary line;
                        # enforce a text icon prefix instead of custom emoji.
                        summary = value[key]
                        first = as_list(summary)[0] if is_list(summary) else summary
                        self.assertIsInstance(first, str)
                        assert isinstance(first, str)
                        if self.EMOJI_RE.search(first):
                            self.assertRegex(first, r"^(?:⚠️|🌫️|🔆|💡|🔭|📅) ")
                        self.assertNotIn('"type": "custom_emoji"', json.dumps(summary))
                        continue
                    walk(value.get(key))
                for nested in as_objects(value.get("blocks")):
                    walk(nested)
                for row in as_list(value.get("cells")):
                    for cell_dict in as_objects(row):
                        walk(cell_dict.get("text"))
                for item in as_objects(value.get("items")):
                    walk(item)

        walk(blocks)
        return found - self.ALLOWED

    def test_every_weather_view_uses_custom_emoji_chrome(self):
        weather = make_weather()
        for view in ("default", "hourly", "daily", "indices", "rain"):
            with self.subTest(view=view):
                leftovers = self.system_emoji_in(build_weather_blocks(weather, view))
                self.assertEqual(leftovers, set(), f"{view} 视图残留系统 emoji")

    def test_push_surfaces_use_custom_emoji_chrome(self):
        weather = make_weather()
        surfaces = {
            "rain_alert": build_rain_alert_blocks(weather),
            "alert": build_alert_push_blocks(weather, weather.alerts[0]),
            "event": build_event_push_blocks(
                weather, "高温提示（最高 37°C）", "注意防暑", icon_key="heat"
            ),
        }
        for name, blocks in surfaces.items():
            with self.subTest(surface=name):
                self.assertEqual(
                    self.system_emoji_in(blocks), set(), f"{name} 推送残留系统 emoji"
                )

    def test_derived_event_titles_carry_an_icon_key(self):
        weather = make_weather()
        assert weather.air_quality is not None
        weather.air_quality.aqi = 500
        weather.daily[0].temp_max = 40
        events = derived_events(weather)
        self.assertTrue(events)
        for key, icon_key, title, _detail in events:
            self.assertIn(icon_key, UI_ICON_CODES, f"{key} 的图标 key 未注册")
            self.assertEqual(
                self.EMOJI_RE.findall(title), [], f"{key} 标题不应再内嵌系统 emoji"
            )


class WeatherRichDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg: TelegramHarness = TelegramHarness()

    @override
    async def asyncSetUp(self) -> None:
        rich.reset()
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        await self.tg.close()
        rich.reset()

    @staticmethod
    def sent_message() -> Message:
        return Message(message_id=101, date=datetime(2026, 7, 27), chat=Chat(42, "private"))

    async def test_first_chart_upload_is_embedded_in_one_rich_message(self) -> None:
        api_call = AsyncMock(return_value=self.sent_message())
        remember = AsyncMock()
        chart = PreparedChart(chart_type="rain", caption="逐小时降水", png_bytes=b"chart")
        with patch.object(type(self.tg.bot), "do_api_request", new=api_call), patch(
            "core.handlers.messages.remember_chart_file_id", new=remember,
        ):
            _ = await send_weather_view(self.tg.context(), 42, make_weather(), chart=chart)
        api_call.assert_awaited_once()
        args, kwargs = await_arguments(api_call)
        self.assertEqual(args[0], "sendRichMessage")
        self.assertFalse(self.tg.payloads("sendMessage"))
        payload = as_object(kwargs["api_kwargs"])
        self.assertIsInstance(payload["weather_chart"], InputFile)
        photo = next(b for b in as_objects(as_object(payload["rich_message"])["blocks"]) if b.get("type") == "photo")
        self.assertEqual(as_object(photo["photo"])["media"], "attach://weather_chart")
        remember.assert_awaited_once()

    async def test_cached_chart_uses_file_id_without_attachment(self) -> None:
        api_call = AsyncMock(return_value=self.sent_message())
        chart = PreparedChart(chart_type="rain", caption="逐小时降水", file_id="cached-chart-file-id")
        with patch.object(type(self.tg.bot), "do_api_request", new=api_call), patch(
            "core.handlers.messages.remember_chart_file_id", new=AsyncMock(),
        ):
            _ = await send_weather_view(self.tg.context(), 42, make_weather(), chart=chart)
        payload = as_object(await_arguments(api_call)[1]["api_kwargs"])
        self.assertNotIn("weather_chart", payload)
        photo = next(b for b in as_objects(as_object(payload["rich_message"])["blocks"]) if b.get("type") == "photo")
        self.assertEqual(as_object(photo["photo"])["media"], "cached-chart-file-id")

    async def test_uploaded_rich_photo_file_id_is_cached_from_raw_response(self) -> None:
        message = Message(
            101, datetime(2026, 7, 27), Chat(42, "private"),
            api_kwargs={"rich_message": {"blocks": [{"type": "photo", "photo": [
                {"file_id": "small"}, {"file_id": "largest-rich-file-id"},
            ]}]}},
        )
        saved = AsyncMock()
        with patch("services.chart_cache.cache.set", new=saved):
            await remember_chart_file_id(make_weather(), "rain", message)
        self.assertEqual(await_arguments(saved)[0][1], "largest-rich-file-id")

    async def test_rich_failure_falls_back_to_one_text_message(self) -> None:
        send_rich = AsyncMock(return_value=None)
        with patch.object(rich, "send_rich", new=send_rich):
            _ = await send_weather_view(self.tg.context(), 42, make_weather())
        send_rich.assert_awaited_once()
        self.assertEqual(len(self.tg.payloads("sendMessage")), 1)

    async def test_edit_replaces_or_removes_embedded_chart_in_place(self) -> None:
        edit = AsyncMock(return_value=True)
        chart = PreparedChart(chart_type="rain", caption="逐小时降水", png_bytes=b"chart")
        with patch.object(rich, "edit_rich", new=edit):
            self.assertTrue(await edit_weather_view(self.tg.context(), make_weather(), chat_id=42, message_id=101, chart=chart))
            with_chart = await_arguments(edit)[1]
            self.assertIn("weather_chart", as_object(with_chart["attachments"]))
            self.assertTrue(any(b.get("type") == "photo" for b in as_objects(with_chart["blocks"])))
            self.assertTrue(await edit_weather_view(self.tg.context(), make_weather(), chat_id=42, message_id=101, view_type="indices"))
            without_chart = await_arguments(edit)[1]
            self.assertIsNone(without_chart["attachments"])
            self.assertFalse(any(b.get("type") == "photo" for b in as_objects(without_chart["blocks"])))


class WeatherCallbackChartTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.tg: TelegramHarness = TelegramHarness()
        self.weather: WeatherData = make_weather()
        self.deps: BotDependencies = BotDependencies(FakeWeather(self.weather), FakeReports())

    @override
    async def asyncSetUp(self) -> None:
        await self.tg.start()

    @override
    async def asyncTearDown(self) -> None:
        await self.tg.close()

    async def test_inline_chart_embeds_into_rich_message_not_a_photo(self) -> None:
        edit = AsyncMock(return_value=True)
        with patch("core.handlers.callbacks.get_cached_chart_file_id", new=AsyncMock(return_value="rain-file-id")), patch(
            "core.handlers.callbacks.edit_weather_view", new=edit,
        ):
            await CallbackHandlers(self.deps).handle_callback(
                self.tg.callback_update("chart|116.68,23.46|rain", inline=True), self.tg.context(None),
            )
        edit.assert_awaited_once()
        kwargs = await_arguments(edit)[1]
        self.assertEqual(kwargs["inline_message_id"], "inline-1")
        chart = kwargs["chart"]
        assert isinstance(chart, PreparedChart)
        self.assertEqual(chart.file_id, "rain-file-id")
        self.assertFalse(self.tg.payloads("editMessageMedia"))

    async def test_inline_text_weather_button_edits_back_in_place(self) -> None:
        edit = AsyncMock(return_value=True)
        with patch("core.handlers.callbacks.edit_weather_view", new=edit):
            await CallbackHandlers(self.deps).handle_callback(
                self.tg.callback_update("tq|116.68,23.46|default|0|0", inline=True), self.tg.context(None),
            )
        edit.assert_awaited_once()
        kwargs = await_arguments(edit)[1]
        self.assertEqual(kwargs["inline_message_id"], "inline-1")
        self.assertEqual(kwargs["view_type"], "default")
        self.assertIsNone(kwargs.get("chart"))
        self.assertFalse(any("无法" in text_value(p.get("text")) for p in self.tg.payloads("answerCallbackQuery")))

    async def test_view_switch_prepares_chart_and_edits_the_same_message(self) -> None:
        await self.check_chart_callback("view", "daily")

    async def test_refresh_prepares_chart_and_edits_the_same_message(self) -> None:
        await self.check_chart_callback("refresh", "rain")

    async def check_chart_callback(self, action: str, view: str) -> None:
        chart = PreparedChart(chart_type="rain", caption="趋势图", file_id="chart-id")
        prepare = AsyncMock(return_value=chart)
        edit = AsyncMock(return_value=True)
        handler = CallbackHandlers(self.deps, weather_handlers=WeatherHandlers(self.deps))
        with patch.object(WeatherHandlers, "prepare_auto_chart", new=prepare), patch(
            "core.handlers.callbacks.edit_weather_view", new=edit,
        ):
            await handler.handle_callback(self.tg.callback_update(f"{action}|116.68,23.46|{view}|0|7"), self.tg.context())
        prepare.assert_awaited_once_with(self.weather, view)
        self.assertEqual(await_arguments(edit)[1]["message_id"], 1)
        self.assertEqual(await_arguments(edit)[1]["chart"], chart)
