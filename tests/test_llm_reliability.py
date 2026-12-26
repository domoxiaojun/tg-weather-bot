"""Terminal states, stream cleanup, coalescing and report cache regressions."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import asyncio
import json
import unittest
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import timedelta
from typing import final, override
from unittest.mock import PropertyMock, patch

import httpx as gemini_httpx
import httpx2 as httpx
from openai import AsyncOpenAI

from domain.models import AirQuality, WarningAlert
from domain.payloads import ObjectMap, as_object, decode_json
from services.llm import GeminiProvider, LLMProvider, LLMService, OpenAIProvider, ReportGenerationError
from tests.support import FakeRedis, override_settings, sample_weather
from utils.cache import CacheManager


def response_body(status: str = "completed", text: str = "天气晴朗。") -> ObjectMap:
    return {
        "id": "resp_test", "object": "response", "created_at": 1, "model": "test",
        "status": status, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}]}],
    }


@final
class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, events: list[ObjectMap], *, hold: bool = False) -> None:
        self.events = events
        self.hold = hold
        self.closed = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for event in self.events:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
        self.started.set()
        if self.hold:
            _ = await self.release.wait()

    @override
    async def aclose(self) -> None:
        self.closed = True


@final
class ControlledProvider(LLMProvider):
    def __init__(self, text: str = "天气晴朗。", *, hold: bool = False, error: Exception | None = None) -> None:
        self.model = "test-model"
        self.text = text
        self.hold = hold
        self.error = error
        self.calls = 0
        self.closed_streams = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def generate_report(self, system_prompt: str, user_prompt: str) -> str:
        _ = system_prompt, user_prompt
        self.calls += 1
        self.started.set()
        if self.hold:
            _ = await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.text

    @override
    async def generate_report_stream(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        _ = system_prompt, user_prompt
        self.calls += 1
        try:
            yield self.text
            self.started.set()
            if self.hold:
                _ = await self.release.wait()
            if self.error is not None:
                raise self.error
        finally:
            self.closed_streams += 1


async def openai_provider(transport: httpx.MockTransport, mode: str = "responses") -> OpenAIProvider:
    provider = OpenAIProvider("test", model="test", api_mode=mode, reasoning_effort="none")
    await provider.client.close()
    provider.client = AsyncOpenAI(api_key="test", max_retries=0, http_client=httpx.AsyncClient(transport=transport))
    return provider


class ProviderTerminalTests(unittest.IsolatedAsyncioTestCase):
    async def test_responses_nonstream_requires_completed_status(self) -> None:
        for status in ("completed", "incomplete", "in_progress", "failed"):
            with self.subTest(status=status):
                def respond(request: httpx.Request) -> httpx.Response:
                    payload = as_object(decode_json(request.content))
                    self.assertEqual(as_object(payload["reasoning"])["effort"], "none")
                    return httpx.Response(200, json=response_body(status))

                provider = await openai_provider(httpx.MockTransport(respond))
                try:
                    if status == "completed":
                        self.assertEqual(await provider.generate_report("system", "user"), "天气晴朗。")
                    else:
                        with self.assertRaises(ReportGenerationError):
                            _ = await provider.generate_report("system", "user")
                finally:
                    await provider.aclose()

    async def test_responses_stream_incomplete_failure_and_eof_close_stream(self) -> None:
        delta: ObjectMap = {"type": "response.output_text.delta", "delta": "部分正文", "item_id": "msg_test", "output_index": 0, "content_index": 0, "sequence_number": 1}
        for terminal in (None, "response.incomplete", "response.failed", "error", "response.completed"):
            with self.subTest(terminal=terminal):
                events = [delta]
                if terminal:
                    events.append({"type": terminal, "response": response_body("incomplete"), "code": "failed", "message": "test", "param": None, "sequence_number": 2})
                stream = TrackingStream(events)
                provider = await openai_provider(httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)))
                try:
                    with self.assertRaises(ReportGenerationError):
                        _ = [part async for part in provider.generate_report_stream("s", "u")]
                    self.assertTrue(stream.closed)
                finally:
                    await provider.aclose()

    async def test_completed_stream_closes_without_waiting_for_eof(self) -> None:
        stream = TrackingStream([{"type": "response.completed", "response": response_body(), "sequence_number": 1}], hold=True)
        provider = await openai_provider(httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)))
        try:
            async def collect() -> list[str]:
                return [part async for part in provider.generate_report_stream("s", "u")]
            self.assertEqual(await asyncio.wait_for(collect(), 0.5), ["天气晴朗。"])
            self.assertTrue(stream.closed)
        finally:
            await provider.aclose()

    async def test_stream_cancellation_closes_network_response(self) -> None:
        stream = TrackingStream([], hold=True)
        provider = await openai_provider(httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)))
        async def collect() -> None:
            _ = [part async for part in provider.generate_report_stream("s", "u")]
        task = asyncio.create_task(collect())
        try:
            _ = await stream.started.wait()
            _ = task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(stream.closed)
        finally:
            await provider.aclose()

    async def test_chat_completions_terminal_reason_in_both_modes(self) -> None:
        for finish in ("stop", "length", "content_filter", None):
            for streaming in (False, True):
                with self.subTest(finish=finish, streaming=streaming):
                    body: ObjectMap = {
                        "id": "chat_test", "object": "chat.completion", "created": 1, "model": "test",
                        "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": "正文"}}],
                    }
                    stream = TrackingStream([{**body, "object": "chat.completion.chunk", "choices": [{"index": 0, "finish_reason": finish, "delta": {"content": "正文"}}]}])
                    provider = await openai_provider(httpx.MockTransport(lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream) if streaming else httpx.Response(200, json=body)), "chat_completions")
                    try:
                        async def generate() -> str:
                            return "".join([part async for part in provider.generate_report_stream("s", "u")]) if streaming else await provider.generate_report("s", "u")
                        if finish == "stop":
                            self.assertEqual(await generate(), "正文")
                        else:
                            with self.assertRaises(ReportGenerationError):
                                _ = await generate()
                        if streaming:
                            self.assertTrue(stream.closed)
                    finally:
                        await provider.aclose()

    async def test_gemini_terminal_reason_and_non_thought_text(self) -> None:
        for reason in ("STOP", "MAX_TOKENS", None):
            provider = GeminiProvider("test", api_mode="generate_content")
            if provider.client is not None:
                await provider.client.aclose()
            provider.client = gemini_httpx.AsyncClient(transport=gemini_httpx.MockTransport(lambda _request: gemini_httpx.Response(200, json={"candidates": [{"finishReason": reason, "content": {"parts": [{"text": "内部推理", "thought": True}, {"text": "天气正文"}]}}]})))
            try:
                if reason == "STOP":
                    self.assertEqual(await provider.generate_report("s", "u"), "天气正文")
                else:
                    with self.assertRaises(ReportGenerationError):
                        _ = await provider.generate_report("s", "u")
            finally:
                await provider.aclose()


class ReportLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_titles_timestamps_and_markup_are_not_cached(self) -> None:
        for body in ("", "  \n ", "<b> </b>", "\u200b", "天气日报\n🕐 数据时间：12:00", "🤖 Generated by test-model", "a" * 3900):
            with self.subTest(body=body[:20]):
                redis = FakeRedis()
                cache = CacheManager()
                cache.redis = redis
                provider = ControlledProvider(body)
                service = LLMService(provider)
                with patch("utils.cache.cache", cache), override_settings(llm_streaming=False, llm_report_cache_ttl_seconds=60):
                    first = await service.generate_weather_report_result(sample_weather())
                    second = await service.generate_weather_report_result(sample_weather())
                self.assertFalse(first.available)
                self.assertFalse(second.available)
                self.assertIn(first.error, {"report_empty", "report_incomplete"})
                self.assertEqual(provider.calls, 2)
                self.assertFalse(redis.values)
                await service.aclose()
                await cache.close()

    async def test_incomplete_and_timeout_results_are_not_cached(self) -> None:
        for timeout in (False, True):
            provider = ControlledProvider(hold=timeout, error=None if timeout else ReportGenerationError("report_incomplete"))
            service = LLMService(provider)
            cache = CacheManager()
            redis = FakeRedis()
            cache.redis = redis
            with patch("utils.cache.cache", cache), override_settings(llm_streaming=True, llm_report_timeout_seconds=0.03, llm_report_cache_ttl_seconds=60):
                result = await service.generate_weather_report_result(sample_weather())
            self.assertFalse(result.available)
            self.assertEqual(result.error, "report_timeout" if timeout else "report_incomplete")
            self.assertEqual(provider.closed_streams, 1)
            self.assertFalse(redis.values)
            await service.aclose()
            await cache.close()

    async def test_coalescing_cancellation_and_progress_failure_are_isolated(self) -> None:
        provider = ControlledProvider(hold=True)
        service = LLMService(provider)
        seen: list[str] = []
        failed: list[str] = []
        async def progress(text: str) -> None:
            seen.append(text)
        async def bad_progress(text: str) -> None:
            failed.append(text)
            raise RuntimeError("chat unavailable")
        with override_settings(llm_streaming=True, llm_report_cache_ttl_seconds=0):
            weather = sample_weather()
            first = asyncio.create_task(service.generate_weather_report_result(weather, progress))
            second = asyncio.create_task(service.generate_weather_report_result(weather, bad_progress))
            third = asyncio.create_task(service.generate_weather_report_result(weather))
            _ = await provider.started.wait()
            await asyncio.sleep(0)
            _ = third.cancel()
            with self.assertRaises(asyncio.CancelledError):
                _ = await third
            provider.release.set()
            results = await asyncio.gather(first, second)
        self.assertEqual(provider.calls, 1)
        self.assertTrue(all(result.available for result in results))
        self.assertTrue(seen)
        self.assertTrue(failed)
        self.assertEqual(provider.closed_streams, 1)
        await service.aclose()

    async def test_shutdown_cancels_shared_generation_and_reclaims_stream(self) -> None:
        provider = ControlledProvider(hold=True)
        service = LLMService(provider)
        with override_settings(llm_streaming=True, llm_report_cache_ttl_seconds=0):
            waiting = asyncio.create_task(service.generate_weather_report_result(sample_weather()))
            _ = await provider.started.wait()
            await service.aclose()
            with self.assertRaises(asyncio.CancelledError):
                _ = await waiting
            self.assertEqual(provider.closed_streams, 1)
            self.assertFalse((await service.generate_weather_report_result(sample_weather())).available)

    async def test_report_cache_follows_weather_advice_bands(self) -> None:
        cache = CacheManager()
        cache.redis = FakeRedis()
        provider = ControlledProvider()
        service = LLMService(provider)
        self.addAsyncCleanup(service.aclose)
        self.addAsyncCleanup(cache.close)
        data = sample_weather()
        with patch("utils.cache.cache", cache), override_settings(llm_streaming=False, llm_report_cache_ttl_seconds=60):
            for temp, feels, category, calls in (
                (20, 21, "优", 1), (20.2, 21.3, "优", 1), (35, 21.3, "优", 2),
                (35, 38, "优", 3), (35, 38, "中度污染", 4), (35.1, 38.1, "中度污染", 4),
            ):
                data.now_temp, data.now_feels_like = temp, feels
                data.air_quality = AirQuality(category=category)
                self.assertTrue((await service.generate_weather_report_result(data)).available)
                self.assertEqual(provider.calls, calls)

    async def test_warning_revision_model_config_and_target_date_bust_success_cache(self) -> None:
        cache = CacheManager()
        cache.redis = FakeRedis()
        provider = ControlledProvider()
        service = LLMService(provider)
        weather = sample_weather()
        weather.alerts = [WarningAlert(title="暴雨", type="rain", level="蓝色", text="第一版", pub_time=weather.update_time, alert_id="warning")]
        with patch("utils.cache.cache", cache), override_settings(llm_streaming=False, llm_report_cache_ttl_seconds=60):
            self.assertTrue((await service.generate_weather_report_result(weather)).available)
            _ = await service.generate_weather_report_result(weather)
            self.assertEqual(provider.calls, 1)
            weather.alerts[0].level = "红色"
            _ = await service.generate_weather_report_result(weather)
            weather.alerts[0].text = "第二版"
            _ = await service.generate_weather_report_result(weather)
            weather.alerts[0].title = "暴雨预警升级"
            _ = await service.generate_weather_report_result(weather)
            provider.model = "other-model"
            _ = await service.generate_weather_report_result(weather)
            with override_settings(openai_temperature=0.5):
                _ = await service.generate_weather_report_result(weather)
            _ = await service.generate_weather_report_result(weather, target_date=weather.local_today - timedelta(days=1))
            with patch.object(type(weather), "local_today", new=PropertyMock(return_value=weather.local_today + timedelta(days=1))):
                _ = await service.generate_weather_report_result(weather)
            self.assertEqual(provider.calls, 8)
        await service.aclose()
        await cache.close()
