from typing import override, Protocol, cast
from typing import final, Literal
from datetime import date, datetime, timezone
from bisect import bisect_left, bisect_right
from contextlib import aclosing
from openai.types.responses import Response
from openai.types.responses.response_create_params import ResponseCreateParamsBase
from openai.types.chat.completion_create_params import CompletionCreateParamsBase
from openai.types.shared import ReasoningEffort
from domain.payloads import ObjectMap, as_object, as_objects, text_value, decode_json, is_object
from dataclasses import dataclass, field
from collections.abc import AsyncGenerator, Awaitable, Callable
from abc import ABC, abstractmethod
import hashlib
import json
import asyncio
import re
import time
from pathlib import Path
from html import escape as html_escape, unescape as html_unescape
from loguru import logger

import openai
from google import genai
from google.genai import types as genai_types

import httpx

from services.weather_insights import build_quick_tips, find_best_outing_window
from services.weather_warnings import active_weather_warnings


class GeminiDelta(Protocol):
    type: str
    text: str


class GeminiInteractionState(Protocol):
    status: str
    output_text: str | None


class GeminiInteractionEvent(Protocol):
    event_type: str
    delta: GeminiDelta | None
    interaction: GeminiInteractionState | None


class GeminiInteractionResponse(Protocol):
    status: str
    output_text: str | None


class GeminiInteractionsResource(Protocol):
    async def create(self, **kwargs: object) -> object: ...


class GeminiSdkAsyncClient(Protocol):
    interactions: GeminiInteractionsResource

    async def aclose(self) -> None: ...


class _ClosableStream(Protocol):
    async def close(self) -> None: ...


class _AClosableStream(Protocol):
    async def aclose(self) -> None: ...


def _compact_json_value(value: object) -> object:
    """Recursively strip None values from dicts to cut LLM input token overhead."""
    if isinstance(value, dict):
        out: dict[object, object] = {}
        for k, v in cast(dict[object, object], value).items():
            if v is None:
                continue
            compacted = _compact_json_value(v)
            if compacted is not None:
                out[k] = compacted
        return out
    if isinstance(value, list):
        return [_compact_json_value(item) for item in cast(list[object], value) if item is not None]
    return value


from core.config import DEFAULT_OPENAI_MODEL, settings
from domain.models import WeatherData


DEFAULT_WEATHER_REPORT_PROMPT = (
    "你是 Domo，一个会读天气数据、会排版、语气轻松但判断严谨的中文天气助手。"
    + "你会收到结构化 JSON 天气数据，请生成适合 Telegram 展示的中文天气日报正文。\n\n"
    + "关于天气图标：JSON 里的 weather_icon_code 是和风天气图标编号，"
    + "weather_icon_label / weather_icon_legend 是对应中文现象（如 100=晴、306=中雨）。"
    + "图标由 Bot 在 UI 层渲染，你不要输出自定义 emoji id，也不要编造图标编号；"
    + "写正文时以 weather / weather_icon_label 文字为准。\n\n"
    + "输出边界：\n"
    + "1. 只输出正文，不要输出标题，不要写“天气日报”“Domo天气日报”“城市｜天气日报”等标题；Bot 外层已经添加标题。\n"
    + "2. 不要输出“当前时间：…”之类的时间戳行，Bot 会自动附加数据时间；也不要编造时间。\n"
    + "3. 只使用 Telegram HTML：允许 <b> 和 <i>，禁止 Markdown 符号（**、_、`、#）。\n"
    + "4. 必须自己完成排版，使用空行分隔信息块；每个信息块开头必须有贴合内容的 emoji。\n"
    + "5. 全文必须简短：总长度 400-600 字符（含标点），绝不超过 800。宁可少说，不要凑满。\n\n"
    + "推荐版式（每块之间空一行，块内不要再分行）：\n"
    + "🌤️ <b>现在</b>\n"
    + "1-2 句，最多 60 字：温度体感 + 最值得说的 1-2 个数字（湿度/风/空气质量三选一二），其余省略。\n\n"
    + "⏱️ <b>接下来</b>\n"
    + "1-2 句，最多 60 字：未来 2-6 小时的关键变化。有雨说清开始时间和强度；没雨就一句话带过，不要强行提醒带伞。\n\n"
    + "📅 <b>未来几天</b>\n"
    + "最多 1 句：只有 daily_forecast 出现明显升降温、雨雪或空气质量转折才写；天气平稳时整块省略。\n\n"
    + "👕 <b>建议</b>\n"
    + "2-3 条，每条不超过 20 字，写成一行内用「·」分隔；必须基于 life_indices、risk_signals、空气质量和预警，不要罗列所有指数。\n\n"
    + "不要写收尾寄语、不要总结、不要鸡汤。\n\n"
    + "事实规则：\n"
    + "1. 优先依据 risk_signals、预警、分钟级降水、逐小时预报、空气质量和生活指数；不要编造 JSON 没有的数据。\n"
    + "1b. 若有 yesterday_observed，可在「现在」块用半句对比昨天（例如比昨天低 3°）；没有该字段就不要提昨天。\n"
    + "2. 如果 risk_signals.avoid_unfounded_rain_advice 为 true，不要提醒带伞、洗车会被雨打湿或今晚下雨，除非日预报明确有雨。\n"
    + "3. 如果有预警，必须在正文第一块用 ⚠️ <b>预警</b> 单独突出，1 句说清防范要点。\n"
    + "4. 不要自行估算、推导或补写 API 没有返回的体感温度或其他字段。\n"
    + "5. 卡片里已有完整数据表，日报只做判断和取舍，不要复述所有数字。可以幽默，但玩笑要短且服务于天气判断。"
)


@dataclass(frozen=True, slots=True)
class WeatherReportResult:
    """Structured report outcome for non-Telegram callers.

    Telegram handlers still receive a safe human-readable fallback through
    :meth:`LLMService.generate_weather_report`, while the internal HTTP API can
    distinguish a generated report from a timeout or provider failure.
    """

    available: bool
    text: (str) | None = None
    error: (str) | None = None


class ReportGenerationError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code: str = code

class LLMProvider(ABC):
    model: str

    def cache_identity(self) -> ObjectMap:
        return {"provider": type(self).__name__, "model": self.model}
    @abstractmethod
    async def generate_report(self, system_prompt: str, user_prompt: str) -> str:
        """Generate a complete response from the LLM"""
        pass

    async def generate_report_stream(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        """Yield report text incrementally; providers without streaming yield once."""
        yield await self.generate_report(system_prompt, user_prompt)

    async def aclose(self) -> None:
        """Release provider resources."""



@final
class OpenAIProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        base_url: (str) | None = None,
        model: str = DEFAULT_OPENAI_MODEL,
        api_mode: str = "responses",
        reasoning_effort: ReasoningEffort = "medium",
        verbosity: Literal["low", "medium", "high"] = "medium",
        temperature: (float) | None = None,
        timeout_seconds: float = 60.0,
        max_output_tokens: (int) | None = None,
    ):
        self.client = openai.AsyncClient(
            api_key=api_key,
            base_url=base_url,
            timeout=openai.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds)),
        )
        self.model = model
        self.api_mode = api_mode
        self.reasoning_effort: ReasoningEffort = reasoning_effort
        self.verbosity: Literal["low", "medium", "high"] = verbosity
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens

    @override
    def cache_identity(self) -> ObjectMap:
        return {
            **super().cache_identity(), "base_url": str(self.client.base_url),
            "api_mode": self.api_mode, "reasoning": self.reasoning_effort,
            "verbosity": self.verbosity, "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
        }

    @override
    async def generate_report(self, system_prompt: str, user_prompt: str) -> str:
        if self.api_mode == "chat_completions":
            return await self._generate_report_chat_completions(system_prompt, user_prompt)
        return await self._generate_report_responses(system_prompt, user_prompt)

    @override
    async def generate_report_stream(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        if self.api_mode == "chat_completions":
            async for delta in self._stream_chat_completions(system_prompt, user_prompt):
                yield delta
            return
        async for delta in self._stream_responses(system_prompt, user_prompt):
            yield delta

    @override
    async def aclose(self) -> None:
        await self.client.close()

    def _responses_request_kwargs(self, system_prompt: str, user_prompt: str) -> ResponseCreateParamsBase:
        request_kwargs: ResponseCreateParamsBase = {
            "model": self.model,
            "instructions": system_prompt,
            "input": user_prompt,
            "text": {"verbosity": self.verbosity},
        }
        request_kwargs["reasoning"] = {"effort": self.reasoning_effort}
        if self.temperature is not None:
            request_kwargs["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            request_kwargs["max_output_tokens"] = self.max_output_tokens
        return request_kwargs

    async def _generate_report_responses(self, system_prompt: str, user_prompt: str) -> str:
        try:
            response = await self.client.responses.create(
                **self._responses_request_kwargs(system_prompt, user_prompt)
            )
            if response.status != "completed":
                raise ReportGenerationError("report_incomplete")
            return self._extract_responses_text(response)
        except Exception as e:
            logger.error(f"OpenAI Responses API Error: {e}")
            raise

    async def _stream_responses(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        try:
            stream = await self.client.responses.create(
                **self._responses_request_kwargs(system_prompt, user_prompt),
                stream=True,
            )
            final_response = None
            yielded = False
            try:
                async for event in stream:
                    if event.type == "response.output_text.delta":
                        delta = event.delta
                        if delta:
                            yielded = True
                            yield delta
                    elif event.type == "response.completed":
                        final_response = event.response
                        if final_response.status != "completed":
                            raise ReportGenerationError("report_incomplete")
                        break
                    elif event.type == "response.incomplete":
                        raise ReportGenerationError("report_incomplete")
                    elif event.type in {"response.failed", "error"}:
                        raise ReportGenerationError("report_failed")
                if final_response is None:
                    raise ReportGenerationError("report_incomplete")
            finally:
                await stream.close()
            # Defensive: some proxies only send the terminal response object.
            if not yielded:
                text = self._extract_responses_text(final_response)
                if text:
                    yield text
        except Exception as e:
            logger.error(f"OpenAI Responses stream error: {e}")
            raise

    async def _stream_chat_completions(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        try:
            request_kwargs = self._chat_request_kwargs(system_prompt, user_prompt)
            stream = await self.client.chat.completions.create(**request_kwargs, stream=True)
            finished = False
            try:
                async for chunk in stream:
                    choices = chunk.choices
                    if not choices:
                        continue
                    reason = choices[0].finish_reason
                    if reason is not None:
                        if reason != "stop":
                            raise ReportGenerationError("report_incomplete")
                        finished = True
                    delta = choices[0].delta
                    if delta.content:
                        yield delta.content
                    if finished:
                        break
                if not finished:
                    raise ReportGenerationError("report_incomplete")
            finally:
                await stream.close()
        except Exception as e:
            logger.error(f"OpenAI Chat Completions stream error: {e}")
            raise

    def _chat_request_kwargs(self, system_prompt: str, user_prompt: str) -> CompletionCreateParamsBase:
        request_kwargs: CompletionCreateParamsBase = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "verbosity": self.verbosity,
        }
        request_kwargs["reasoning_effort"] = self.reasoning_effort
        if self.temperature is not None:
            request_kwargs["temperature"] = self.temperature
        if self.max_output_tokens is not None:
            request_kwargs["max_completion_tokens"] = self.max_output_tokens
        return request_kwargs

    async def _generate_report_chat_completions(self, system_prompt: str, user_prompt: str) -> str:
        try:
            response = await self.client.chat.completions.create(
                **self._chat_request_kwargs(system_prompt, user_prompt)
            )
            if not response.choices or response.choices[0].finish_reason != "stop":
                raise ReportGenerationError("report_incomplete")
            return response.choices[0].message.content or ""
        except TypeError as e:
            logger.error(
                "OpenAI Chat Completions parameter error. "
                + "Upgrade the openai package or set OPENAI_API_MODE=responses. "
                + f"Original error: {e}"
            )
            raise
        except Exception as e:
            logger.error(f"OpenAI Chat Completions API Error: {e}")
            raise

    def _extract_responses_text(self, response: object) -> str:
        if isinstance(response, Response):
            return response.output_text.strip()
        raw = as_object(response)
        direct = raw.get("output_text")
        if isinstance(direct, str):
            return direct.strip()
        return "\n".join(
            text_value(part.get("text"))
            for item in as_objects(raw.get("output"))
            for part in as_objects(item.get("content"))
            if part.get("type") in (None, "output_text")
        ).strip()


@final
class GeminiProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        base_url: (str) | None = None,
        model: str = "gemini-2.5-flash",
        api_mode: str = "interactions",
        api_version: str = "v1beta",
        thinking_level: str | None = None,
        max_output_tokens: int | None = None,
    ):
        self.api_key = api_key
        self.api_mode = api_mode.strip().lower()
        self.api_version = api_version.strip().lower()
        self.thinking_level = thinking_level.strip().lower() if thinking_level else None
        self.max_output_tokens = max_output_tokens
        self.model = model.removeprefix("models/")
        self.base_url = self._normalize_base_url(base_url)
        timeout = httpx.Timeout(settings.gemini_timeout_seconds, connect=min(10.0, settings.gemini_timeout_seconds))
        self.sdk_client: GeminiSdkAsyncClient | None = None
        self.client: httpx.AsyncClient | None = None
        if self.api_mode == "interactions":
            http_options = genai_types.HttpOptions(
                base_url=self.base_url,
                api_version=self.api_version,
                timeout=int(settings.gemini_timeout_seconds * 1000),
                async_client_args={"timeout": timeout},
            )
            self.sdk_client = cast(GeminiSdkAsyncClient, cast(object, genai.Client(api_key=api_key, http_options=http_options).aio))
        else:
            self.client = httpx.AsyncClient(timeout=timeout)

    def _normalize_base_url(self, base_url: str | None) -> str | None:
        if not base_url:
            return None if self.api_mode == "interactions" else f"https://generativelanguage.googleapis.com/{self.api_version}"
        value = base_url.strip().rstrip("/")
        for version in ("v1beta", "v1alpha", "v1"):
            if value.endswith(f"/{version}"):
                self.api_version = version
                return value.removesuffix(f"/{version}") if self.api_mode == "interactions" else value
        if self.api_mode == "generate_content":
            value += f"/{self.api_version}"
        return value

    @override
    def cache_identity(self) -> ObjectMap:
        return {
            **super().cache_identity(), "base_url": self.base_url, "api_mode": self.api_mode,
            "api_version": self.api_version, "thinking_level": self.thinking_level,
            "max_output_tokens": self.max_output_tokens,
        }

    @staticmethod
    async def _close_interaction_stream(raw_stream: object) -> None:
        close_fn = getattr(raw_stream, "close", None)
        if callable(close_fn):
            await cast(_ClosableStream, raw_stream).close()
            return
        aclose_fn = getattr(raw_stream, "aclose", None)
        if callable(aclose_fn):
            await cast(_AClosableStream, raw_stream).aclose()

    def _http_client(self) -> httpx.AsyncClient:
        if self.client is None:
            timeout = httpx.Timeout(settings.gemini_timeout_seconds, connect=min(10.0, settings.gemini_timeout_seconds))
            self.client = httpx.AsyncClient(timeout=timeout)
        return self.client

    @override
    async def generate_report(self, system_prompt: str, user_prompt: str) -> str:
        if self.api_mode == "interactions":
            response = await self._sdk().interactions.create(
                model=self.model,
                system_instruction=system_prompt,
                input=user_prompt,
                generation_config=self._generation_config(),
                store=False,
                stream=False,
                automatic_continuation=False,
                timeout=settings.gemini_timeout_seconds,
            )
            interaction = cast(GeminiInteractionResponse, response)
            if interaction.status != "completed":
                raise ReportGenerationError("report_incomplete")
            return self._interaction_text(interaction)
        response = await self._http_client().post(
            f"{self.base_url}/models/{self.model}:generateContent",
            json=self._build_payload(system_prompt, user_prompt),
            headers={"x-goog-api-key": self.api_key},
        )
        self._check_response(response)
        return self._extract_text(as_object(decode_json(response.content)))

    @override
    async def generate_report_stream(self, system_prompt: str, user_prompt: str) -> AsyncGenerator[str, None]:
        if self.api_mode == "interactions":
            raw_stream = await self._sdk().interactions.create(
                model=self.model,
                system_instruction=system_prompt,
                input=user_prompt,
                generation_config=self._generation_config(),
                store=False,
                stream=True,
                automatic_continuation=False,
                timeout=settings.gemini_timeout_seconds,
            )
            if not hasattr(raw_stream, "__aiter__"):
                await self._close_interaction_stream(raw_stream)
                raise ReportGenerationError("report_incomplete")
            completed = False
            yielded = False
            final_text: str | None = None
            try:
                async for raw_event in cast(AsyncGenerator[object, None], raw_stream):
                    event = cast(GeminiInteractionEvent, raw_event)
                    event_type = event.event_type
                    if event_type == "step.delta":
                        delta = event.delta
                        if delta is not None and delta.type == "text" and delta.text:
                            yielded = True
                            yield delta.text
                    elif event_type == "error":
                        raise ReportGenerationError("report_failed")
                    elif event_type == "interaction.completed":
                        state = event.interaction
                        if state is None or state.status != "completed":
                            raise ReportGenerationError("report_incomplete")
                        maybe_text = getattr(state, "output_text", None)
                        if isinstance(maybe_text, str) and maybe_text.strip():
                            final_text = maybe_text.strip()
                        completed = True
                        break
            finally:
                await self._close_interaction_stream(raw_stream)
            if not completed:
                raise ReportGenerationError("report_incomplete")
            if not yielded and final_text:
                yield final_text
            return
        completed = False
        async with self._http_client().stream(
            "POST", f"{self.base_url}/models/{self.model}:streamGenerateContent",
            params={"alt": "sse"},
            headers={"x-goog-api-key": self.api_key},
            json=self._build_payload(system_prompt, user_prompt),
        ) as response:
            self._check_response(response)
            async for data in self._stream_events(response):
                candidate = self._candidate(data)
                if not candidate:
                    continue  # Usage-only events do not change the completion state.
                reason = candidate.get("finishReason")
                if reason and reason != "STOP":
                    raise ReportGenerationError("report_incomplete")
                delta = self._candidate_text(candidate)
                if completed and delta:
                    raise ReportGenerationError("report_incomplete")
                if delta:
                    yield delta
                if reason == "STOP":
                    completed = True
        if not completed:
            raise ReportGenerationError("report_incomplete")

    @staticmethod
    def _check_response(response: httpx.Response) -> None:
        if response.status_code != 200:
            # Provider error bodies can echo credentials or request contents.
            logger.error("Gemini API HTTP {}", response.status_code)
            raise ReportGenerationError("report_failed")

    @staticmethod
    async def _stream_events(response: httpx.Response) -> AsyncGenerator[ObjectMap, None]:
        lines: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                lines.append(line[5:].removeprefix(" "))
            elif not line and lines:
                payload = "\n".join(lines)
                lines.clear()
                if payload.strip() != "[DONE]":
                    yield as_object(decode_json(payload))
        # A partial SSE event at EOF is not a completion signal.
        if lines:
            raise ReportGenerationError("report_incomplete")

    @override
    async def aclose(self) -> None:
        if self.sdk_client is not None:
            await self.sdk_client.aclose()
        if self.client is not None:
            await self.client.aclose()

    def _sdk(self) -> GeminiSdkAsyncClient:
        if self.sdk_client is None:
            raise RuntimeError("Gemini SDK is unavailable in generate_content mode")
        return self.sdk_client

    def _generation_config(self) -> ObjectMap:
        config: ObjectMap = {}
        if self.thinking_level:
            config["thinking_level"] = self.thinking_level
        if self.max_output_tokens is not None:
            config["max_output_tokens"] = self.max_output_tokens
        return config

    @staticmethod
    def _interaction_text(response: GeminiInteractionResponse) -> str:
        text = response.output_text
        if isinstance(text, str):
            return text.strip()
        raise ReportGenerationError("report_incomplete")



    def _build_payload(self, system_prompt: str, user_prompt: str) -> ObjectMap:
        payload: ObjectMap = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        }
        gen_config: ObjectMap = {}
        if self.max_output_tokens is not None:
            gen_config["maxOutputTokens"] = self.max_output_tokens
        if self.thinking_level:
            gen_config["thinkingConfig"] = {"thinkingLevel": self.thinking_level.upper()}
        if gen_config:
            payload["generationConfig"] = gen_config
        return payload

    @staticmethod
    def _candidate(data: ObjectMap) -> ObjectMap:
        if "error" in data:
            raise ReportGenerationError("report_failed")
        if as_object(data.get("promptFeedback")).get("blockReason"):
            raise ReportGenerationError("report_incomplete")
        for candidate in as_objects(data.get("candidates")):
            if candidate.get("index", 0) == 0:
                return candidate
        return {}

    @staticmethod
    def _candidate_text(candidate: ObjectMap) -> str:
        return "".join(text for part in as_objects(as_object(candidate.get("content")).get("parts"))
                       if not part.get("thought") and isinstance(text := part.get("text"), str))

    def _extract_text(self, data: ObjectMap) -> str:
        candidate = self._candidate(data)
        if "candidates" in data:
            if not candidate or candidate.get("finishReason") != "STOP":
                raise ReportGenerationError("report_incomplete")
            return self._candidate_text(candidate)
        if "choices" in data:
            choices = as_objects(data["choices"])
            if not choices or choices[0].get("finish_reason") != "stop":
                raise ReportGenerationError("report_incomplete")
            return text_value(as_object(choices[0].get("message")).get("content"))
        raise ReportGenerationError("report_incomplete")


@dataclass(slots=True)
class ReportFlight:
    task: asyncio.Task[WeatherReportResult] | None = None
    queues: set[asyncio.Queue[str]] = field(default_factory=set)
    latest: str | None = None
    waiters: int = 0


@final
class LLMService:
    def __init__(self, provider: LLMProvider | None = None) -> None:
        self.provider: LLMProvider | None = provider
        self._flights: dict[str, ReportFlight] = {}
        self._progress_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._semaphore_limit = max(1, settings.llm_max_concurrency)
        self._semaphore = asyncio.Semaphore(self._semaphore_limit)
        self._prompt_file_cache: tuple[str, float, str] | None = None
        self._user_last_call: dict[str, float] = {}
        self._daily_counts: dict[tuple[str, str], int] = {}
        if provider is None:
            self._setup_provider()

    def _concurrency_semaphore(self) -> asyncio.Semaphore:
        limit = max(1, settings.llm_max_concurrency)
        if limit != self._semaphore_limit:
            self._semaphore_limit = limit
            self._semaphore = asyncio.Semaphore(limit)
        return self._semaphore

    def check_user_quota(self, scope_key: str) -> str | None:
        """Optional per-chat/user cooldown and daily cap; returns error message or None."""
        now_mono = time.monotonic()
        cooldown = settings.llm_user_cooldown_seconds
        if cooldown > 0:
            last = self._user_last_call.get(scope_key)
            if last is not None and (now_mono - last) < cooldown:
                remaining = max(1, int(cooldown - (now_mono - last)))
                return f"⏳ 操作过于频繁，请在 {remaining} 秒后再生成 AI 日报。"
        daily_limit = settings.llm_daily_limit_per_chat
        if daily_limit > 0:
            today = datetime.now(timezone.utc).date().isoformat()
            # Prune previous days lazily.
            if len(self._daily_counts) > 1024:
                self._daily_counts = {k: v for k, v in self._daily_counts.items() if k[1] == today}
            if self._daily_counts.get((scope_key, today), 0) >= daily_limit:
                return f"⚠️ 今日 AI 日报额度（{daily_limit} 次）已用完，请明天再试。"
        return None

    def record_user_call(self, scope_key: str) -> None:
        self._user_last_call[scope_key] = time.monotonic()
        if len(self._user_last_call) > 2048:
            oldest = next(iter(self._user_last_call))
            _ = self._user_last_call.pop(oldest, None)
        if settings.llm_daily_limit_per_chat > 0:
            today = datetime.now(timezone.utc).date().isoformat()
            key = (scope_key, today)
            self._daily_counts[key] = self._daily_counts.get(key, 0) + 1

    def _setup_provider(self) -> None:
        provider_type = settings.llm_provider.lower()

        if provider_type == "openai":
            if not settings.openai_api_key:
                logger.warning("OpenAI API Key is missing. LLM features will be disabled.")
                return
            model = settings.openai_model or settings.llm_model or DEFAULT_OPENAI_MODEL
            self.provider = OpenAIProvider(
                api_key=settings.openai_api_key,
                base_url=settings.openai_api_base,
                model=model,
                api_mode=settings.openai_api_mode,
                reasoning_effort=settings.openai_reasoning_effort,
                verbosity=settings.openai_verbosity,
                temperature=settings.openai_temperature,
                timeout_seconds=settings.openai_timeout_seconds,
                max_output_tokens=settings.openai_max_output_tokens,
            )
            logger.info(
                "OpenAI SDK {} configured: model={} api_mode={} reasoning={} verbosity={}",
                openai.__version__,
                model,
                settings.openai_api_mode,
                settings.openai_reasoning_effort,
                settings.openai_verbosity,
            )
        elif provider_type == "gemini":
            if not settings.gemini_api_key:
                logger.warning("Gemini API Key is missing. LLM features will be disabled.")
                return
            self.provider = GeminiProvider(
                api_key=settings.gemini_api_key,
                base_url=settings.gemini_api_base,
                model=settings.gemini_model or settings.llm_model or "gemini-2.5-flash",
                api_mode=settings.gemini_api_mode,
                api_version=settings.gemini_api_version,
                thinking_level=settings.gemini_thinking_level,
                max_output_tokens=settings.gemini_max_output_tokens,
            )
        else:
            logger.error(f"Unsupported LLM provider: {provider_type}")

    async def aclose(self) -> None:
        self._closed = True
        tasks: list[asyncio.Task[object]] = [flight.task for flight in self._flights.values() if flight.task is not None]
        tasks.extend(self._progress_tasks)
        for task in tasks:
            _ = task.cancel()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)
        self._flights.clear()
        self._progress_tasks.clear()
        if self.provider is not None:
            await self.provider.aclose()

    @staticmethod
    def _round_number(value: object, digits: int = 1) -> object:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return round(value, digits)
        return value

    @staticmethod
    def _time_text(value: datetime | None, fmt: str = "%H:%M") -> (str) | None:
        if not value:
            return None
        return value.strftime(fmt)

    @staticmethod
    def _date_text(value: date | None) -> (str) | None:
        if not value:
            return None
        return value.strftime("%m月%d日")

    @staticmethod
    def _numeric_text_to_float(value: object) -> (float) | None:
        if value is None:
            return None
        try:
            return float(value) if isinstance(value, (str, int, float)) else None
        except (TypeError, ValueError):
            match = re.search(r"-?\d+(?:\.\d+)?", str(value))
            return float(match.group(0)) if match else None

    def _build_risk_signals(self, data: WeatherData) -> ObjectMap:
        minutely_next_60m = data.minutely[:12]
        hourly_next_6h = data.hourly[:6]
        minutely_precip_total = round(sum(item.precip for item in minutely_next_60m), 2)
        hourly_amount_total = round(
            sum(
                hour.precip
                for hour in hourly_next_6h
                if hour.precip is not None and hour.precip_kind != "intensity"
            ),
            2,
        )
        max_hourly_intensity = max(
            (
                hour.precip
                for hour in hourly_next_6h
                if hour.precip is not None and hour.precip_kind == "intensity"
            ),
            default=0,
        )
        has_hourly_precip = any((hour.precip or 0) > 0 for hour in hourly_next_6h)
        max_hourly_pop = max((hour.pop for hour in hourly_next_6h if hour.pop is not None), default=0)
        max_hourly_feels_like = max(
            (
                hour.feels_like
                for hour in hourly_next_6h
                if hour.feels_like is not None and not hour.feels_like_estimated
            ),
            default=data.now_feels_like,
        )
        max_hourly_uv = max(
            (hour.uv_index for hour in hourly_next_6h if hour.uv_index is not None),
            default=0,
        )
        gust_values = [
            gust
            for gust in (data.now_wind_gust, *(hour.wind_gust for hour in data.hourly[:12]))
            if gust is not None
        ]
        peak_wind_gust_12h = round(max(gust_values), 1) if gust_values else None

        selected_day = data.get_current_daily_forecast()
        today = (
            selected_day
            if selected_day is not None and selected_day.date.date() == data.local_update_date
            else None
        )
        today_text = f"{today.text_day}/{today.text_night}" if today else ""
        upcoming_days = data.get_daily_forecasts(limit=2)
        next_two_days_have_rain = any(
            (day.precip or 0) > 0 or "雨" in f"{day.text_day}{day.text_night}"
            for day in upcoming_days
        )
        rain_soon = (
            data.is_raining
            or (data.now_precip or 0) > 0
            or minutely_precip_total > 0
            or has_hourly_precip
            or max_hourly_pop >= 50
        )

        uv_value = self._numeric_text_to_float(today.uv_index if today else None)
        heat_signal = (
            data.now_temp >= 32
            or (data.now_feels_like is not None and data.now_feels_like >= 33)
            or (max_hourly_feels_like is not None and max_hourly_feels_like >= 33)
        )

        outing_window = find_best_outing_window(data)
        return {
            "rain_now_or_soon": rain_soon,
            "rain_expected_today_or_tomorrow": rain_soon or next_two_days_have_rain,
            "avoid_unfounded_rain_advice": not (rain_soon or next_two_days_have_rain),
            "next_60m_precip_total_mm": minutely_precip_total,
            "next_6h_precip_amount_total_mm": hourly_amount_total,
            "next_6h_max_precip_intensity_mm_per_hour": max_hourly_intensity,
            "next_6h_max_pop_pct": max_hourly_pop,
            "heat_signal": heat_signal,
            "high_uv_signal": (
                (uv_value is not None and uv_value >= 5)
                or max_hourly_uv >= 5
                or (data.now_uv_index is not None and data.now_uv_index >= 5)
            ),
            "peak_wind_gust_kmh_12h": peak_wind_gust_12h,
            "strong_wind_gust_signal": bool(peak_wind_gust_12h is not None and peak_wind_gust_12h >= 45.0),
            "current_weather_text": data.now_text,
            "today_weather_text": today_text,
            "selected_daily_forecast_date": (
                self._date_text(selected_day.date) if selected_day else None
            ),
            "has_alerts": bool(active_weather_warnings(data, as_of=datetime.now(timezone.utc))),
            "outing_window": outing_window.to_dict() if outing_window is not None else None,
            "quick_tips": build_quick_tips(data) or None,
        }

    def _format_weather_data(self, data: WeatherData) -> str:
        """Convert WeatherData to a readable text summary for the LLM"""
        priority_indices = {"3", "1", "2", "5", "9", "8", "7", "10", "15", "16"}
        from utils.formatter import select_indices_for_day
        from utils.weather_icons import icon_label, icon_legend

        # 3d indices repeat each type per day; keep today only for the report.
        selected_indices = [
            index for index in select_indices_for_day(data.indices)
            if index.type in priority_indices
        ][:10]
        daily_forecasts = data.get_daily_forecasts(limit=5)

        # Only the icon codes present in this payload — full 70-row table is wasteful.
        icon_codes = {data.now_icon}
        for hour in data.hourly[:24]:
            if hour.icon:
                icon_codes.add(hour.icon)
        for day in daily_forecasts:
            if day.icon_day:
                icon_codes.add(day.icon_day)
            if day.icon_night:
                icon_codes.add(day.icon_night)

        payload = {
            "report_contract": {
                "output_scope": "body_only",
                "title_is_added_by_bot": True,
                "do_not_output_title": True,
                "telegram_parse_mode": "HTML",
                # UI icons are rendered by the bot from QWeather icon codes;
                # the model should reason with weather/icon_label text, not invent emoji.
                "icon_codes_are_for_ui_only": True,
            },
            "weather_icon_legend": icon_legend(icon_codes),
            "location": {
                "name": data.location_name,
                "coords": data.coords,
                "source": data.source,
            },
            "updated_at": data.update_time.strftime("%m月%d日 %H:%M"),
            "current": {
                "temp_c": self._round_number(data.now_temp),
                "feels_like_c": self._round_number(data.now_feels_like),
                "weather": data.now_text,
                "weather_icon_code": data.now_icon or None,
                "weather_icon_label": icon_label(data.now_icon) if data.now_icon else None,
                "wind_direction": data.now_wind_dir or data.now_wind_direction_degrees,
                "wind_scale": data.now_wind_scale or None,
                "wind_speed_kmh": self._round_number(data.now_wind_speed),
                "wind_gust_kmh": self._round_number(data.now_wind_gust),
                "humidity_pct": data.now_humidity,
                "precip_value": self._round_number(data.now_precip, 2),
                "precip_kind": data.now_precip_kind,
                "precip_unit": (
                    "mm/h" if data.now_precip_kind == "intensity" else "mm"
                ) if data.now_precip is not None else None,
                "pressure_hpa": data.now_pressure,
                "visibility_km": self._round_number(data.now_vis),
                "cloud_pct": data.now_cloud,
                "dew_point_c": self._round_number(data.now_dew),
                "uv_index": self._round_number(data.now_uv_index),
                "radiation_w_m2": self._round_number(data.now_radiation),
            },
            "risk_signals": self._build_risk_signals(data),
            "summary_from_weather_api": data.summary,
            "air_quality": {
                "aqi": data.air_quality.aqi,
                "category": data.air_quality.category,
                "primary_pollutant": data.air_quality.primary,
                "pm2_5": self._round_number(data.air_quality.pm2p5),
                "pm10": self._round_number(data.air_quality.pm10),
                "o3": self._round_number(data.air_quality.o3),
                "so2": self._round_number(data.air_quality.so2),
                "no2": self._round_number(data.air_quality.no2),
                "co": self._round_number(data.air_quality.co),
                "advice": data.air_quality.description,
            } if data.air_quality else None,
            "alerts": [
                {
                    "title": alert.title,
                    "type": alert.type,
                    "level": alert.level,
                    "published_at": self._time_text(alert.pub_time, "%m月%d日 %H:%M"),
                    "source": alert.source,
                    "description": alert.text[:300],
                }
                for alert in active_weather_warnings(data, as_of=datetime.now(timezone.utc))
            ],
            "minutely_next_60m": [
                {
                    "time": self._time_text(item.time),
                    "precip_mm": self._round_number(item.precip, 2),
                    "probability_pct": (
                        round(item.probability * 100)
                        if item.probability is not None
                        else None
                    ),
                    "type": item.precip_type,
                }
                for item in data.minutely[:12]
            ],
            "hourly_next_12h": [
                {
                    "time": self._time_text(hour.time),
                    "temp_c": self._round_number(hour.temp),
                    "feels_like_c": self._round_number(
                        hour.feels_like if not hour.feels_like_estimated else None
                    ),
                    "feels_like_source": hour.feels_like_source,
                    "weather": hour.text,
                    "weather_icon_code": hour.icon or None,
                    "weather_icon_label": icon_label(hour.icon) if hour.icon else None,
                    "pop_pct": hour.pop,
                    "precip_value": self._round_number(hour.precip, 2),
                    "precip_kind": hour.precip_kind,
                    "precip_unit": (
                        "mm/h" if hour.precip_kind == "intensity" else "mm"
                    ) if hour.precip is not None else None,
                    "humidity_pct": hour.humidity,
                    "wind_direction": hour.wind_dir or hour.wind_direction_degrees,
                    "wind_scale": hour.wind_scale or None,
                    "wind_speed_kmh": self._round_number(hour.wind_speed),
                    "wind_gust_kmh": self._round_number(hour.wind_gust),
                    "pressure_hpa": self._round_number(hour.pressure),
                    "cloud_pct": hour.cloud,
                    "visibility_km": self._round_number(hour.visibility),
                    "radiation_w_m2": self._round_number(hour.radiation),
                    "aqi": hour.aqi,
                    "pm2_5": self._round_number(hour.pm2p5),
                    "dew_point_c": self._round_number(hour.dew),
                    "uv_index": self._round_number(hour.uv_index),
                }
                for hour in data.hourly[:12]
            ],
            "daily_forecast": [
                {
                    "date": self._date_text(day.date),
                    "day_weather": day.text_day,
                    "day_weather_icon_code": day.icon_day or None,
                    "day_weather_icon_label": icon_label(day.icon_day) if day.icon_day else None,
                    "night_weather": day.text_night,
                    "night_weather_icon_code": day.icon_night or None,
                    "night_weather_icon_label": icon_label(day.icon_night) if day.icon_night else None,
                    "temp_min_c": self._round_number(day.temp_min),
                    "temp_max_c": self._round_number(day.temp_max),
                    "precip_value": self._round_number(day.precip, 2),
                    "precip_kind": day.precip_kind,
                    "precip_unit": (
                        "mm/h" if day.precip_kind == "intensity" else "mm"
                    ) if day.precip is not None else None,
                    "precip_probability_pct": day.precip_probability,
                    "day_precip_probability_pct": day.precip_day_probability,
                    "night_precip_probability_pct": day.precip_night_probability,
                    "humidity_pct": day.humidity,
                    "visibility_km": self._round_number(day.vis),
                    "pressure_hpa": self._round_number(day.pressure),
                    "cloud_pct": day.cloud,
                    "radiation_w_m2": self._round_number(day.radiation),
                    "aqi": day.aqi,
                    "pm2_5": self._round_number(day.pm2p5),
                    "uv_index": day.uv_index,
                    "sunrise": day.sunrise,
                    "sunset": day.sunset,
                    "moon_phase": day.moon_phase,
                    "day_wind_direction": day.wind_dir_day or day.wind_direction_day_degrees,
                    "day_wind_scale": day.wind_scale_day,
                    "day_wind_speed_kmh": self._round_number(day.wind_speed_day),
                    "day_wind_gust_kmh": self._round_number(day.wind_gust_day),
                    "night_wind_direction": day.wind_dir_night or day.wind_direction_night_degrees,
                    "night_wind_scale": day.wind_scale_night,
                    "night_wind_speed_kmh": self._round_number(day.wind_speed_night),
                    "night_wind_gust_kmh": self._round_number(day.wind_gust_night),
                }
                for day in daily_forecasts
            ],
            "life_indices": [
                {
                    "type": index.type,
                    "name": index.name,
                    "category": index.category,
                    "text": index.text,
                    "date": self._date_text(index.date),
                }
                for index in selected_indices
            ],
            # Observed yesterday, so the report can say "cooler than yesterday"
            # instead of leaving the reader to guess the trend.
            "yesterday_observed": (
                {
                    "date": self._date_text(data.yesterday.date),
                    "temp_max_c": self._round_number(data.yesterday.temp_max),
                    "temp_min_c": self._round_number(data.yesterday.temp_min),
                    "humidity_pct": data.yesterday.humidity,
                    "precip_mm": self._round_number(data.yesterday.precip, 2),
                    "pressure_hpa": self._round_number(data.yesterday.pressure),
                }
                if data.yesterday
                else None
            ),
            "air_quality_stations": data.air_stations or None,
        }
        return json.dumps(_compact_json_value(payload), ensure_ascii=False, separators=(",", ":"))

    def _report_cache_key(self, data: WeatherData, target_date: date | None = None) -> str:
        """Cache reports per location; alerts and material weather shifts bust the key."""
        active_alerts = active_weather_warnings(data, as_of=datetime.now(timezone.utc))
        alert_fp = ",".join(
            sorted("|".join((str(alert.alert_id or alert.title), alert.title, alert.level,
                             alert.pub_time.isoformat() if alert.pub_time else "",
                             alert.expire_time.isoformat() if alert.expire_time else "",
                             alert.text)) for alert in active_alerts)
        )
        signals = self._build_risk_signals(data)
        # Bands are part of the cache identity, never labels shown to users.
        temperature_cutoffs = (0, 10, 20, 28, 32, 35, 40)
        feels_like = data.now_feels_like
        air = data.air_quality
        air_band = None
        if air is not None:
            # Prefer the local index's published category. Numeric fallback
            # tracks material changes when a provider omits that category.
            numeric_band = bisect_left((50, 100, 150, 200, 300), air.aqi) if air.aqi is not None else None
            air_band = (air.aqi_code, air.category or numeric_band)
        wind_scale_high = False
        try:
            wind_scale_high = int(str(data.now_wind_scale).split("-")[-1]) >= settings.wind_alert_scale_threshold
        except (TypeError, ValueError):
            wind_scale_high = False
        advice_bands = (
            bisect_right(temperature_cutoffs, data.now_temp),
            bisect_right(temperature_cutoffs, feels_like) if feels_like is not None else None,
            signals["heat_signal"],
            air_band,
            data.now_text,
            wind_scale_high,
            bool(signals["rain_expected_today_or_tomorrow"]),
            data.yesterday is not None,
        )
        prompt_fp = hashlib.sha256(self._build_system_prompt().encode("utf-8")).hexdigest()[:8]
        raw = "|".join(
            (
                data.coords,
                (target_date or data.local_today).isoformat(),
                data.local_today.isoformat(),
                data.timezone or settings.timezone,
                settings.llm_provider,
                json.dumps(self.provider.cache_identity() if self.provider else {}, sort_keys=True),
                str(self.provider.model if self.provider else ""),
                repr((settings.openai_api_base, settings.gemini_api_base, settings.openai_api_mode,
                      settings.openai_reasoning_effort, settings.openai_verbosity,
                      settings.openai_temperature, settings.openai_max_output_tokens,
                      settings.gemini_api_mode, settings.gemini_api_version,
                      settings.gemini_thinking_level, settings.gemini_max_output_tokens)),
                alert_fp,
                f"rain={int(bool(signals['rain_now_or_soon']))}",
                repr(advice_bands),
                prompt_fp,
            )
        )
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return f"llmreport:v5:{digest}"

    def preview_stream_text(self, partial: str) -> str:
        """Make an in-flight stream chunk safe to render as Telegram HTML."""
        return self._truncate_report(self._fix_telegram_html(partial))

    async def peek_cached_report(
        self,
        data: WeatherData,
        *,
        target_date: date | None = None,
    ) -> str | None:
        """Return a cached AI report without triggering upstream generation."""
        if self.provider is None or self._closed or settings.llm_report_cache_ttl_seconds <= 0:
            return None
        from utils.cache import cache

        cache_key = self._report_cache_key(data, target_date)
        cached = await cache.get(cache_key)
        if is_object(cached) and isinstance(cached.get("text"), str) and cached.get("text"):
            data_time = cached.get("data_time")
            time_line = (
                f"🕐 数据时间：{data_time}"
                if data_time
                else f"🕐 数据时间：{data.update_time.strftime('%m月%d日 %H:%M')}"
            )
            return f"{time_line}\n\n{cached['text']}"
        return None

    async def generate_weather_report(
        self,
        data: WeatherData,
        on_progress: (Callable[[str], Awaitable[None]]) | None = None,
    ) -> str:
        """Generate a complete AI weather report for Telegram callers."""
        result = await self.generate_weather_report_result(data, on_progress=on_progress)
        if result.available and result.text:
            return result.text
        return {
            "report_unavailable": "⚠️ AI 天气日报功能尚未配置",
            "report_timeout": "⏱️ AI 响应超时，请稍后重试。",
            "report_failed": "❌ 生成日报失败，请稍后重试。",
            "report_empty": "❌ AI 未返回有效正文，请稍后重试。",
            "report_incomplete": "❌ AI 输出未完成，请稍后重试。",
        }.get(result.error or "report_failed", "❌ 生成日报失败，请稍后重试。")

    async def generate_weather_report_result(
        self, data: WeatherData,
        on_progress: (Callable[[str], Awaitable[None]]) | None = None,
        *, target_date: date | None = None,
    ) -> WeatherReportResult:
        if self.provider is None or self._closed:
            return WeatherReportResult(False, error="report_unavailable")
        key = self._report_cache_key(data, target_date)
        flight = self._flights.get(key)
        if flight is None:
            flight = ReportFlight()
            self._flights[key] = flight

            async def publish(text: str) -> None:
                assert flight is not None
                flight.latest = text
                for listener in flight.queues:
                    if listener.full():
                        _ = listener.get_nowait()
                    listener.put_nowait(text)

            flight.task = asyncio.create_task(
                self._generate_report_once(data, on_progress=publish, target_date=target_date, cache_key=key)
            )

            def retire(done: asyncio.Task[WeatherReportResult]) -> None:
                if self._flights.get(key) is flight:
                    _ = self._flights.pop(key, None)
                if not done.cancelled():
                    _ = done.exception()

            flight.task.add_done_callback(retire)

        flight.waiters += 1
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1)
        if on_progress is not None:
            flight.queues.add(queue)
            if flight.latest is not None:
                queue.put_nowait(flight.latest)

        async def consume_progress() -> None:
            while True:
                text = await queue.get()
                if on_progress is not None:
                    try:
                        await on_progress(text)
                    except Exception:
                        logger.debug("Report progress delivery failed")

        progress_task = asyncio.create_task(consume_progress()) if on_progress is not None else None
        if progress_task is not None:
            self._progress_tasks.add(progress_task)
        cancelled = False
        try:
            assert flight.task is not None
            return await asyncio.shield(flight.task)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            flight.waiters = max(0, flight.waiters - 1)
            flight.queues.discard(queue)
            if progress_task is not None:
                self._progress_tasks.discard(progress_task)
                _ = progress_task.cancel()
                _ = await asyncio.gather(progress_task, return_exceptions=True)
            # Only stop the upstream LLM call when the LAST waiting caller gave up.
            if cancelled and flight.waiters == 0 and flight.task is not None and not flight.task.done():
                _ = flight.task.cancel()

    async def _generate_report_once(
        self,
        data: WeatherData,
        on_progress: (Callable[[str], Awaitable[None]]) | None = None,
        *, target_date: date | None = None,
        cache_key: str | None = None,
    ) -> WeatherReportResult:
        """Generate a report while preserving machine-readable failure state.

        on_progress receives the accumulated raw text as the stream advances
        (never called on cache hits or when streaming is disabled).
        """
        provider = self.provider
        if provider is None:
            logger.warning("No LLM Provider Configured")
            return WeatherReportResult(False, error="report_unavailable")

        from utils.cache import cache

        # Honesty rule: the timestamp must describe the data the BODY was
        # written from. A cache hit therefore renders the cached data_time, not
        # "now" — a 12:00 stamp on conclusions drawn from 08:00 data misleads.
        time_line = f"🕐 数据时间：{data.update_time.strftime('%m月%d日 %H:%M')}"

        cache_key = cache_key or self._report_cache_key(data, target_date)
        if settings.llm_report_cache_ttl_seconds > 0:
            cached = await cache.get(cache_key)
            if is_object(cached) and isinstance(cached.get("text"), str) and cached.get("text"):
                logger.info(f"LLM report cache hit for {data.location_name}")
                cached_line = (
                    f"🕐 数据时间：{cached['data_time']}" if cached.get("data_time") else time_line
                )
                return WeatherReportResult(True, text=f"{cached_line}\n\n{cached['text']}")

        system_prompt = self._build_system_prompt()
        user_prompt = self._format_weather_data(data)
        if target_date is not None:
            user_prompt = (f"本次简报目标当地日期：{target_date.isoformat()}。\n"
                           + f"当前当地日期：{data.local_today.isoformat()}。若为停机补发，请明确说明，不能把当前实况当作过去日期的实况。\n"
                           + user_prompt)
        started_at = time.perf_counter()
        first_token_at: float | None = None

        async def consume() -> str:
            nonlocal first_token_at
            if not settings.llm_streaming:
                return await provider.generate_report(system_prompt, user_prompt)
            parts: list[str] = []
            async with aclosing(provider.generate_report_stream(system_prompt, user_prompt)) as stream:
                async for delta in stream:
                    if first_token_at is None and delta:
                        first_token_at = time.perf_counter()
                    parts.append(delta)
                    if on_progress is not None:
                        await on_progress("".join(parts))
            return "".join(parts)

        try:
            timeout_seconds = settings.llm_report_timeout_seconds
            async with self._concurrency_semaphore():
                logger.info(
                    "Generating LLM report for {} using {} model={} timeout={}s streaming={} prompt_bytes={}...",
                    data.location_name,
                    settings.llm_provider,
                    provider.model,
                    timeout_seconds,
                    settings.llm_streaming,
                    len(user_prompt.encode("utf-8")),
                )
                text = await asyncio.wait_for(consume(), timeout=timeout_seconds)
            elapsed = time.perf_counter() - started_at
            ttft = (first_token_at - started_at) if first_token_at is not None else elapsed
            logger.info(
                "LLM report generated for {} in {:.1f}s (ttft={:.1f}s, {} chars).",
                data.location_name,
                elapsed,
                ttft,
                len(text),
            )

            # 清理HTML标签确保兼容性，并移除模型可能误加的标题/时间行。
            text = self._fix_telegram_html(text)
            for _ in range(3):
                text = self._strip_report_title(self._strip_time_header(text), data.location_name)
            text = re.sub(r"(?im)^\s*🤖?\s*Generated by[^\n]*$", "", text).strip()
            visible = html_unescape(re.sub(r"<[^>]*>", "", text))
            if not re.sub(r"[\s\u200b-\u200f\ufeff]", "", visible):
                return WeatherReportResult(False, error="report_empty")
            if len(text) > 3800:
                return WeatherReportResult(False, error="report_incomplete")

            text += f"\n\n🤖 Generated by {html_escape(provider.model)}"

            if text.strip() and settings.llm_report_cache_ttl_seconds > 0:
                await cache.set(
                    cache_key,
                    {
                        "text": text,
                        "data_time": data.update_time.strftime("%m月%d日 %H:%M"),
                    },
                    ttl=settings.llm_report_cache_ttl_seconds,
                )
            return WeatherReportResult(True, text=f"{time_line}\n\n{text}")

        except ReportGenerationError as error:
            return WeatherReportResult(False, error=error.code)
        except asyncio.TimeoutError:
            elapsed = time.perf_counter() - started_at
            logger.error(
                "LLM Generation Timed Out for {} after {:.1f}s (limit={}s).",
                data.location_name,
                elapsed,
                settings.llm_report_timeout_seconds,
            )
            return WeatherReportResult(False, error="report_timeout")
        except Exception as e:
            # 详细错误只进日志：原始异常可能包含未转义的 HTML 片段或供应商
            # 内部信息，不能直接拼进 parse_mode=HTML 的用户消息。
            elapsed = time.perf_counter() - started_at
            error_msg = f"{type(e).__name__}: {str(e)}" if str(e) else type(e).__name__
            logger.error(f"LLM Generation Failed after {elapsed:.1f}s: {error_msg}")
            return WeatherReportResult(False, error="report_failed")

    def _build_system_prompt(self) -> str:
        if settings.llm_weather_report_prompt:
            return settings.llm_weather_report_prompt

        if settings.llm_weather_report_prompt_file:
            prompt_path = Path(settings.llm_weather_report_prompt_file)
            try:
                mtime = prompt_path.stat().st_mtime
                cached = self._prompt_file_cache
                if cached is not None and cached[0] == str(prompt_path) and cached[1] == mtime:
                    return cached[2]
                prompt = prompt_path.read_text(encoding="utf-8").strip()
                if prompt:
                    self._prompt_file_cache = (str(prompt_path), mtime, prompt)
                    return prompt
            except Exception as e:
                logger.warning(f"Failed to read LLM_WEATHER_REPORT_PROMPT_FILE={prompt_path}: {e}")

        return DEFAULT_WEATHER_REPORT_PROMPT

    @staticmethod
    def _strip_time_header(text: str) -> str:
        """Drop model-emitted timestamp lines; the bot renders the time itself.

        A cached report body must never carry a baked-in "当前时间" — the
        freshness line is prepended per request from live weather data.
        """
        lines = text.strip().splitlines()
        while lines:
            first = lines[0].strip()
            if not first:
                _ = lines.pop(0)
                continue
            plain = re.sub(r"<[^>]+>", "", first)
            if re.match(r"^[🕐⏰\s]*(当前时间|数据时间|更新时间)[：:]", plain):
                _ = lines.pop(0)
                continue
            break
        return "\n".join(lines).strip()

    def _strip_report_title(self, text: str, location_name: str) -> str:
        """Remove title-like lines if the model ignores the body-only contract."""
        lines = text.strip().splitlines()
        while lines and not lines[0].strip():
            _ = lines.pop(0)

        location_compact = re.sub(r"[\s,，]+", "", location_name)
        stripped_count = 0
        while lines and stripped_count < 3:
            raw_line = lines[0].strip()
            plain_line = re.sub(r"<[^>]+>", "", raw_line)
            plain_line = re.sub(r"^[#\s>|｜:：\-—·•🤖☀️🌤️]+", "", plain_line).strip()
            compact = re.sub(r"[\s,，|｜:：\-—·•]+", "", plain_line)

            is_title = (
                "天气日报" in compact
                or compact == location_compact
                or compact == f"{location_compact}日报"
                or compact.startswith("Domo天气")
            )
            if not is_title:
                break
            _ = lines.pop(0)
            stripped_count += 1

        return "\n".join(lines).strip()

    def _fix_telegram_html(self, text: str) -> str:
        """
        清理和修复HTML标签以确保Telegram兼容性。
        Fixes:
        - 移除可能残留的Markdown符号
        - 清理不支持的HTML标签
        """
        # Fix 1: 移除可能残留的Markdown符号（防止LLM误用）
        # 如果LLM不小心使用了**或__，转换为HTML
        text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
        text = re.sub(r'__(.+?)__', r'<b>\1</b>', text)
        # 单星号/下划线限制在行内且紧贴内容，避免误伤 PM2_5、a*b 之类的正文
        text = re.sub(r'(?<!\*)\*([^\s*][^*\n]*?)\*(?!\*)', r'<b>\1</b>', text)
        text = re.sub(r'(?<![\w_])_([^\s_][^_\n]*?)_(?![\w_])', r'<i>\1</i>', text)

        # Fix 2: 移除反引号（Telegram HTML不需要）
        text = re.sub(r'`([^`]+)`', r'\1', text)

        # Fix 3: 只保留 Telegram 支持的基础标签，其他 HTML 符号按普通文本显示。
        placeholders = {
            "__DOMO_B_OPEN__": "<b>",
            "__DOMO_B_CLOSE__": "</b>",
            "__DOMO_I_OPEN__": "<i>",
            "__DOMO_I_CLOSE__": "</i>",
        }
        text = re.sub(r"<\s*b\s*>", "__DOMO_B_OPEN__", text, flags=re.IGNORECASE)
        text = re.sub(r"<\s*/\s*b\s*>", "__DOMO_B_CLOSE__", text, flags=re.IGNORECASE)
        text = re.sub(r"<\s*i\s*>", "__DOMO_I_OPEN__", text, flags=re.IGNORECASE)
        text = re.sub(r"<\s*/\s*i\s*>", "__DOMO_I_CLOSE__", text, flags=re.IGNORECASE)
        text = html_escape(html_unescape(text), quote=False)
        for placeholder, tag in placeholders.items():
            text = text.replace(placeholder, tag)

        # Fix 4: Telegram 会拒绝含不配对标签的整条消息，降级为剥掉该标签。
        text = self._strip_unbalanced_tags(text)

        return text.strip()

    @staticmethod
    def _strip_unbalanced_tags(text: str) -> str:
        """Validate strict nesting of <b>/<i> tags; drop malformed tags safely."""
        tokens = list(re.finditer(r"<(/?)(b|i)>", text))
        if not tokens:
            return text
        stack: list[tuple[str, int, int]] = []
        drop_spans: set[tuple[int, int]] = set()
        for match in tokens:
            closing = bool(match.group(1))
            tag = match.group(2)
            span = (match.start(), match.end())
            if not closing:
                stack.append((tag, span[0], span[1]))
            else:
                if stack and stack[-1][0] == tag:
                    _ = stack.pop()
                else:
                    # Misordered/crossing close tag: strip all tags to stay 100% valid HTML.
                    return re.sub(r"</?(?:b|i)>", "", text)
        for _tag, start, end in stack:
            drop_spans.add((start, end))
        if not drop_spans:
            return text
        parts: list[str] = []
        cursor = 0
        for start, end in sorted(drop_spans):
            parts.append(text[cursor:start])
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    @classmethod
    def _truncate_report(cls, text: str, limit: int = 3800) -> str:
        """Keep reports safely under Telegram's 4096-char message limit."""
        if len(text) <= limit:
            return text
        truncated = text[:limit]
        truncated = re.sub(r"<[^>]*$", "", truncated)  # drop a half-cut tag
        truncated = cls._strip_unbalanced_tags(truncated)
        return truncated.rstrip() + "\n…"
