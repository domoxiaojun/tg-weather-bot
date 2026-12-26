"""Bot API 10.1–10.5 rich, ephemeral, and programmatic settings support.

python-telegram-bot 22.8 only carries typed support through Bot API 10.0, so
these newer methods are issued through :meth:`telegram.Bot.do_api_request` —
PTB's documented path for API methods it does not yet wrap. Nested dicts/lists
passed via ``api_kwargs`` are JSON-serialized by PTB's request layer, so the
payload builders below emit plain dicts.

Every call degrades to the caller's existing MarkdownV2/HTML path: helpers
return ``None``/``False`` instead of raising. Capabilities the server rejects
outright are remembered, so an unsupported deployment is probed once rather
than on every message.

Wire format verified against the Bot API 10.5 specification (2026-11-22):
``InputRichMessage`` carries ``blocks``/``html``/``markdown`` (never
``text``/``parse_mode``), table cells require ``align`` and ``valign``,
``InputRichBlockExpandableBlockQuotation`` carries ``blocks`` (not ``text``),
and ``sendRichMessageDraft`` is a private-chat-only 30-second preview that must
be followed by ``sendRichMessage`` to persist the result.
"""
from typing import final

import itertools
import warnings
from collections.abc import Sequence
from typing import cast
from domain.payloads import ObjectMap, as_object, is_object

from loguru import logger
from telegram import Bot, InputFile, Message, SentGuestMessage, TelegramObject
from telegram.error import BadRequest, EndPointNotFound, Forbidden
from telegram.warnings import PTBUserWarning

from core.config import settings
from domain.telegram_types import ReplyMarkup

# A RichText is a plain string, a list of RichText, or a typed dict.
type RichText = str | Sequence[RichText] | ObjectMap
type RichBlock = ObjectMap
type RichRow = Sequence[RichText]

# Capability keys tracked independently: one broken surface must not silently
# disable the others.
FEATURE_SEND = "send_rich_message"
FEATURE_EDIT = "edit_rich_message"
FEATURE_DRAFT = "send_rich_message_draft"
FEATURE_INLINE = "inline_rich_message"
FEATURE_GUEST = "guest_rich_message"
FEATURE_EPHEMERAL = "ephemeral_message"
FEATURE_CALLBACK_EPHEMERAL = "callback_ephemeral_message"
FEATURE_EDIT_EPHEMERAL = "edit_ephemeral_message"
FEATURE_SET_SETTINGS = "set_my_settings"

_draft_ids = itertools.count(1)


def next_draft_id() -> int:
    """Draft ids must be non-zero; reusing one animates the change."""
    return next(_draft_ids)


# --------------------------------------------------------------------------- #
# RichText helpers
# --------------------------------------------------------------------------- #

def bold(text: RichText) -> RichBlock:
    return {"type": "bold", "text": text}


def italic(text: RichText) -> RichBlock:
    return {"type": "italic", "text": text}


def code(text: RichText) -> RichBlock:
    return {"type": "code", "text": text}


def marked(text: RichText) -> RichBlock:
    """Highlighted text — useful for warnings and peaks."""
    return {"type": "marked", "text": text}


def link(text: RichText, url: str) -> RichBlock:
    return {"type": "url", "text": text, "url": url}


def custom_emoji(custom_emoji_id: str, alternative_text: str = "▪️") -> RichBlock:
    """Bot API 10.1 ``RichTextCustomEmoji``.

    ``alternative_text`` is shown on clients that cannot render the pack.
    Requires the bot owner to have Telegram Premium (private/group/supergroup)
    or a Fragment username upgrade for broader surfaces.
    """
    return {
        "type": "custom_emoji",
        "custom_emoji_id": str(custom_emoji_id),
        "alternative_text": alternative_text or "▪️",
    }


# --------------------------------------------------------------------------- #
# Block builders (pure — unit-testable without network)
# --------------------------------------------------------------------------- #

def paragraph(text: RichText) -> RichBlock:
    return {"type": "paragraph", "text": text}


def heading(text: RichText, size: int = 3) -> RichBlock:
    """Section heading; size 1 is largest, 6 smallest."""
    return {"type": "heading", "text": text, "size": max(1, min(6, int(size)))}


def divider() -> RichBlock:
    return {"type": "divider"}


def footer(text: RichText) -> RichBlock:
    return {"type": "footer", "text": text}


def thinking(text: RichText) -> RichBlock:
    """Block designed for in-progress AI output."""
    return {"type": "thinking", "text": text}




def blockquote(blocks: Sequence[RichBlock], credit: (RichText) | None = None) -> RichBlock:
    block: RichBlock = {"type": "blockquote", "blocks": blocks}
    if credit is not None:
        block["credit"] = credit
    return block


def details(summary: RichText, blocks: Sequence[RichBlock], *, is_open: bool = False) -> RichBlock:
    """Collapsible section — keeps long views scrollable."""
    block: RichBlock = {"type": "details", "summary": summary, "blocks": blocks}
    if is_open:
        block["is_open"] = True
    return block


def _as_blocks(item: RichText) -> list[RichBlock]:
    """Accept a block, a list of blocks, or bare RichText for list items."""
    if is_object(item) and "type" in item and str(item["type"]) in _BLOCK_TYPES:
        return [item]
    if isinstance(item, Sequence) and not isinstance(item, str) and item:
        blocks = [as_object(entry) for entry in item]
        if all(str(block.get("type")) in _BLOCK_TYPES for block in blocks):
            return blocks
    return [paragraph(item)]


_BLOCK_TYPES = {
    "paragraph",
    "heading",
    "pre",
    "footer",
    "divider",
    "math",
    "anchor",
    "list",
    "blockquote",
    "expandable_blockquote",
    "pullquote",
    "collage",
    "slideshow",
    "table",
    "details",
    "map",
    "animation",
    "audio",
    "photo",
    "video",
    "voice_note",
    "thinking",
}


def bullet_list(items: Sequence[RichText]) -> RichBlock:
    return {"type": "list", "items": [{"blocks": _as_blocks(item)} for item in items]}


def expandable_blockquote(
    content: RichText | Sequence[RichBlock],
    *,
    credit: (RichText) | None = None,
) -> RichBlock:
    """Build a Bot API 10.5 expandable quotation block (``blocks`` field)."""
    block: RichBlock = {"type": "expandable_blockquote", "blocks": _as_blocks(content)}
    if credit is not None:
        block["credit"] = credit
    return block






def cell(
    text: (RichText) | None = None,
    *,
    is_header: bool = False,
    align: str = "left",
    valign: str = "middle",
    colspan: (int) | None = None,
    rowspan: (int) | None = None,
) -> RichBlock:
    """Table cell. ``align``/``valign`` are required by the API, so they default."""
    entry: ObjectMap = {"align": align, "valign": valign}
    if text is not None:
        entry["text"] = text
    if is_header:
        entry["is_header"] = True
    if colspan and colspan > 1:
        entry["colspan"] = colspan
    if rowspan and rowspan > 1:
        entry["rowspan"] = rowspan
    return entry


def table(
    rows: Sequence[RichRow],
    *,
    headers: RichRow | None = None,
    aligns: Sequence[str] | None = None,
    bordered: bool = False,
    striped: bool = False,
    compact: bool = True,
    caption: (RichText) | None = None,
) -> RichBlock:
    """Build a table from raw text rows.

    ``rows`` is a list of rows, each a list of RichText (or pre-built cells).
    ``aligns`` optionally gives a per-column alignment.
    """
    def build_row(values: RichRow, is_header: bool) -> list[ObjectMap]:
        built: list[ObjectMap] = []
        for index, value in enumerate(values):
            if is_object(value) and "align" in value:
                built.append(value)
                continue
            align = "left"
            if aligns and index < len(aligns):
                align = aligns[index]
            elif index:
                align = "right"
            built.append(cell(value, is_header=is_header, align=align))
        return built

    cells: list[list[ObjectMap]] = []
    if headers:
        cells.append(build_row(headers, True))
    cells.extend(build_row(row, False) for row in rows)

    block: ObjectMap = {"type": "table", "cells": cells}
    if bordered:
        block["is_bordered"] = True
    if striped:
        block["is_striped"] = True
    if compact:
        # Bot API 10.3: compact tables use reduced cell spacing.
        block["is_compact"] = compact
    if caption is not None:
        block["caption"] = caption
    return block


def photo_block(
    media: str,
    caption: (RichText) | None = None,
    credit: (RichText) | None = None,
) -> RichBlock:
    """Embed an already-uploaded photo (file_id) inside a rich message.

    This is what lets a chart and a long text body live in one message instead
    of being split by Telegram's 1024-character caption limit.
    """
    block: ObjectMap = {"type": "photo", "photo": {"type": "photo", "media": media}}
    if caption is not None:
        block_caption: ObjectMap = {"text": caption}
        if credit is not None:
            block_caption["credit"] = credit
        block["caption"] = block_caption
    return block


def rich_message(
    *,
    blocks: Sequence[RichBlock] | None = None,
    html: (str) | None = None,
    markdown: (str) | None = None,
    media: Sequence[ObjectMap] | None = None,
    skip_entity_detection: bool = True,
) -> RichBlock:
    """Assemble an InputRichMessage payload.

    Exactly one content source must be given: ``blocks``, ``html`` or
    ``markdown``.
    """
    provided = [name for name, value in (("blocks", blocks), ("html", html), ("markdown", markdown)) if value]
    if len(provided) != 1:
        raise ValueError(f"rich_message needs exactly one of blocks/html/markdown, got {provided}")

    payload: ObjectMap = {}
    if blocks:
        payload["blocks"] = blocks
    elif html:
        payload["html"] = html
    else:
        payload["markdown"] = markdown
    if media:
        payload["media"] = media
    if skip_entity_detection:
        # Weather text is full of numbers and dates; suppress auto-linkification.
        payload["skip_entity_detection"] = True
    return payload


def input_rich_message_content(
    *,
    blocks: Sequence[RichBlock] | None = None,
    html: (str) | None = None,
    markdown: (str) | None = None,
) -> RichBlock:
    """Build Bot API 10.1 ``InputRichMessageContent`` for query results.

    PTB 22.8 does not type this object yet, but its TelegramObject serializer
    safely carries this raw dictionary inside ``InlineQueryResultArticle``.
    The same shape is valid for inline, guest and Web App query results.
    """
    return {"rich_message": rich_message(blocks=blocks, html=html, markdown=markdown)}


def _api_dict(value: object) -> object:
    """Convert PTB TelegramObjects while leaving already-raw payloads intact."""
    return cast(object, value.to_dict()) if isinstance(value, TelegramObject) else value


# --------------------------------------------------------------------------- #
# Transport
# --------------------------------------------------------------------------- #

@final
class RichMessenger:
    """Issues rich/ephemeral calls and remembers what the server rejects."""

    def __init__(self) -> None:
        self._unsupported: set[str] = set()

    def reset(self) -> None:
        self._unsupported.clear()

    @property
    def rich_enabled(self) -> bool:
        return bool(settings.enable_rich_messages)

    @property
    def unsupported_features(self) -> frozenset[str]:
        return frozenset(self._unsupported)

    def supports(self, feature: str) -> bool:
        if feature in {FEATURE_EPHEMERAL, FEATURE_CALLBACK_EPHEMERAL, FEATURE_EDIT_EPHEMERAL}:
            if not settings.enable_ephemeral_messages:
                return False
        elif feature == FEATURE_SET_SETTINGS:
            pass
        elif feature == FEATURE_GUEST:
            if not settings.enable_guest_mode or not self.rich_enabled:
                return False
        elif not self.rich_enabled:
            return False
        return feature not in self._unsupported

    def _disable(self, feature: str, reason: str) -> None:
        if feature in self._unsupported:
            return
        self._unsupported.add(feature)
        logger.warning(
            "Telegram capability '{}' unavailable, falling back permanently: {}",
            feature,
            reason,
        )

    def _handle_error(self, feature: str, error: BaseException) -> None:
        """Classify a failure: disable only when retrying cannot help."""
        if isinstance(error, EndPointNotFound):
            self._disable(feature, "endpoint not found in Bot API")
            return
        if isinstance(error, Forbidden):
            # Chat-level problem (blocked/kicked), not a capability issue.
            logger.debug(f"Rich call forbidden for {feature}: {error}")
            return
        message = str(error)
        if isinstance(error, BadRequest):
            # Some proxies report unsupported methods/parameters as HTTP 400.
            # Match explicit protocol statements only; parse/chat/empty-text
            # errors are request-local and must never disable a capability.
            field = "ephemeral_message_parameters" if feature in {FEATURE_EPHEMERAL, FEATURE_CALLBACK_EPHEMERAL} else "rich_message"
            normalized = message.casefold().removeprefix("bad request:").strip()
            if normalized in {
                "method not found", "unknown method", "method is not supported",
                f"{field} is not supported", f"unsupported parameter: {field}",
                f"unknown parameter: {field}",
            }:
                self._disable(feature, "server explicitly rejects the method or protocol")
                return
            # Payload/chat errors say nothing about server-wide capabilities.
            logger.warning(f"Rich payload rejected ({feature}): {message}")
            return
        logger.warning(f"Rich call failed transiently ({feature}): {type(error).__name__}: {message}")

    async def _call(
        self, bot: Bot, endpoint: str, payload: ObjectMap, feature: str,
        *, return_type: type[TelegramObject] | None = None,
    ) -> object:
        try:
            # PTB warns when do_api_request is used for an endpoint it wraps
            # (editMessageText); the wrapped signature cannot express
            # rich_message without a text, so the warning is expected here.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", PTBUserWarning)
                return cast(object, await bot.do_api_request(endpoint, api_kwargs=payload, return_type=return_type))
        except Exception as error:  # noqa: BLE001 - classified below, never re-raised
            if feature in {FEATURE_EDIT, FEATURE_EDIT_EPHEMERAL} and isinstance(error, BadRequest) and "message is not modified" in str(error).lower():
                return True
            self._handle_error(feature, error)
            return None

    async def send_rich(
        self,
        bot: Bot,
        chat_id: int | str,
        *,
        blocks: Sequence[RichBlock] | None = None,
        html: (str) | None = None,
        reply_markup: ReplyMarkup | None = None,
        disable_notification: (bool) | None = None,
        message_thread_id: (int) | None = None,
        reply_parameters: ObjectMap | None = None,
        attachments: (dict[str, InputFile]) | None = None,
        ephemeral_message_parameters: ObjectMap | None = None,
    ) -> (Message) | None:
        """Send a rich message; returns None when the caller should fall back."""
        if not self.supports(FEATURE_SEND):
            return None
        payload: ObjectMap = {
            "chat_id": chat_id,
            "rich_message": rich_message(blocks=blocks, html=html),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if disable_notification:
            payload["disable_notification"] = True
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_parameters is not None:
            payload["reply_parameters"] = reply_parameters
        if ephemeral_message_parameters is not None:
            payload["ephemeral_message_parameters"] = ephemeral_message_parameters
        if attachments:
            # A rich photo block can reference attach://<name>. Keeping the
            # InputFile as a top-level raw API argument lets PTB emit the
            # matching multipart part without adding an unsupported JSON key.
            payload.update(attachments)
        result = await self._call(bot, "sendRichMessage", payload, FEATURE_SEND, return_type=Message)
        return result if isinstance(result, Message) else None

    async def edit_rich(
        self,
        bot: Bot,
        *,
        chat_id: int | str | None = None,
        message_id: (int) | None = None,
        inline_message_id: (str) | None = None,
        blocks: Sequence[RichBlock] | None = None,
        html: (str) | None = None,
        reply_markup: ReplyMarkup | None = None,
        attachments: (dict[str, InputFile]) | None = None,
    ) -> bool:
        """Replace a message's content with rich content. False → fall back."""
        if not self.supports(FEATURE_EDIT):
            return False
        payload: ObjectMap = {"rich_message": rich_message(blocks=blocks, html=html)}
        if inline_message_id is not None:
            payload["inline_message_id"] = inline_message_id
        else:
            payload["chat_id"] = chat_id
            payload["message_id"] = message_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if attachments:
            payload.update(attachments)
        result = await self._call(bot, "editMessageText", payload, FEATURE_EDIT)
        return result is not None

    async def stream_draft(
        self,
        bot: Bot,
        chat_id: int,
        draft_id: int,
        *,
        blocks: Sequence[RichBlock] | None = None,
        html: (str) | None = None,
        message_thread_id: (int) | None = None,
        can_stop: bool = False,
        keep_on_stop: bool = False,
    ) -> bool:
        """Stream a partial rich message (private chats only, 30s preview).

        The draft is never persisted — the caller must send the final message
        with :meth:`send_rich` once generation finishes.
        """
        if not self.supports(FEATURE_DRAFT):
            return False
        payload: ObjectMap = {
            "chat_id": chat_id,
            "draft_id": draft_id,
            "rich_message": rich_message(blocks=blocks, html=html),
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if can_stop:
            payload["can_stop"] = True
        if keep_on_stop:
            payload["keep_on_stop"] = True
        result = await self._call(bot, "sendRichMessageDraft", payload, FEATURE_DRAFT)
        return result is not None

    async def get_bot_full_info(self, bot: Bot) -> ObjectMap | None:
        """Read Bot API 10.5 ``BotFullInfo`` via ``getMe`` (compatible with PTB 22.8)."""
        try:
            me = await bot.get_me()
            info = as_object(me.to_dict())
            # PTB 22.8 keeps newer BotFullInfo fields in api_kwargs and to_dict().
            for key, value in as_object(me.api_kwargs).items():
                _ = info.setdefault(key, value)
            return info
        except Exception as error:  # noqa: BLE001
            logger.warning(f"获取 BotFullInfo 失败: {error}")
            return None

    async def set_my_settings(
        self,
        bot: Bot,
        *,
        supports_inline_queries: bool | None = None,
        inline_query_placeholder: str | None = None,
        needs_inline_query_location: bool | None = None,
        inline_feedback_share_denominator: int | None = None,
        can_join_groups: bool | None = None,
        can_read_all_group_messages: bool | None = None,
        supports_guest_queries: bool | None = None,
        has_topics_enabled: bool | None = None,
        has_topic_sidebar: bool | None = None,
        allows_users_to_create_topics: bool | None = None,
        callback_query_mode: str | None = None,
    ) -> bool:
        """Bot API 10.5 ``setMySettings``: programmatically update bot configuration."""
        if not self.supports(FEATURE_SET_SETTINGS):
            return False
        raw: dict[str, object] = {
            "supports_inline_queries": supports_inline_queries,
            "inline_query_placeholder": inline_query_placeholder,
            "needs_inline_query_location": needs_inline_query_location,
            "inline_feedback_share_denominator": inline_feedback_share_denominator,
            "can_join_groups": can_join_groups,
            "can_read_all_group_messages": can_read_all_group_messages,
            "supports_guest_queries": supports_guest_queries,
            "has_topics_enabled": has_topics_enabled,
            "has_topic_sidebar": has_topic_sidebar,
            "allows_users_to_create_topics": allows_users_to_create_topics,
            "callback_query_mode": callback_query_mode,
        }
        payload: ObjectMap = {k: v for k, v in raw.items() if v is not None}
        if not payload:
            return True
        result = await self._call(bot, "setMySettings", payload, FEATURE_SET_SETTINGS)
        return result is True

    async def edit_ephemeral(
        self,
        bot: Bot,
        *,
        chat_id: int | str,
        receiver_user_id: int,
        ephemeral_message_id: int,
        text: str | None = None,
        parse_mode: str | None = None,
        blocks: Sequence[RichBlock] | None = None,
        html: str | None = None,
        reply_markup: ReplyMarkup | None = None,
    ) -> bool:
        """Bot API 10.2/10.3 ``editEphemeralMessageText`` for group personal cards."""
        if not self.supports(FEATURE_EDIT_EPHEMERAL):
            return False
        payload: ObjectMap = {
            "chat_id": chat_id,
            "receiver_user_id": receiver_user_id,
            "ephemeral_message_id": ephemeral_message_id,
        }
        if blocks is not None or html is not None:
            if not self.supports(FEATURE_SEND):
                return False
            payload["rich_message"] = rich_message(blocks=blocks, html=html)
        elif text is not None:
            payload["text"] = text
            if parse_mode is not None:
                payload["parse_mode"] = parse_mode
        else:
            return False
        if reply_markup is not None:
            payload["reply_markup"] = _api_dict(reply_markup)
        result = await self._call(bot, "editEphemeralMessageText", payload, FEATURE_EDIT_EPHEMERAL)
        return result is not None

    async def answer_inline_query(
        self,
        bot: Bot,
        inline_query_id: str,
        results: Sequence[object],
        *,
        cache_time: int = 300,
        is_personal: bool = False,
        next_offset: (str) | None = None,
        button: object = None,
    ) -> bool:
        """Answer an inline query containing ``InputRichMessageContent``.

        ``answerInlineQuery`` itself is old, but PTB's typed result union does
        not include the 10.1 rich content variant. Calling through the public
        raw endpoint keeps the new payload intact and gives it an independent
        capability/fallback circuit breaker.
        """
        if not self.supports(FEATURE_INLINE):
            return False
        payload: ObjectMap = {
            "inline_query_id": inline_query_id,
            "results": [_api_dict(result) for result in results],
            "cache_time": cache_time,
            "is_personal": is_personal,
        }
        if next_offset is not None:
            payload["next_offset"] = next_offset
        if button is not None:
            payload["button"] = _api_dict(button)
        result = await self._call(bot, "answerInlineQuery", payload, FEATURE_INLINE)
        return result is True

    async def answer_guest_query(self, bot: Bot, guest_query_id: str, result: object) -> bool:
        """Answer one Guest Mode summon with a rich inline-query result."""
        if not self.supports(FEATURE_GUEST):
            return False
        payload: ObjectMap = {
            "guest_query_id": guest_query_id,
            "result": _api_dict(result),
        }
        sent = await self._call(
            bot,
            "answerGuestQuery",
            payload,
            FEATURE_GUEST,
            return_type=SentGuestMessage,
        )
        return isinstance(sent, SentGuestMessage)

    async def send_callback_ephemeral(self, bot: Bot, callback_query_id: str, text: str) -> bool:
        """10.4: reply only to the clicker, including inline chats we haven't joined.

        Omit chat_id and receiver_user_id together. The caller must separately
        answer the callback; failure falls back to an alert, never a public send.
        """
        if not self.supports(FEATURE_CALLBACK_EPHEMERAL):
            return False
        result = await self._call(bot, "sendMessage", {
            "text": text,
            "ephemeral_message_parameters": {"callback_query_id": callback_query_id},
        }, FEATURE_CALLBACK_EPHEMERAL)
        return result is not None

    async def send_ephemeral(
        self,
        bot: Bot,
        chat_id: int | str,
        text: str,
        receiver_user_id: int,
        *,
        parse_mode: (str) | None = None,
        reply_markup: ReplyMarkup | None = None,
        callback_query_id: (str) | None = None,
        message_thread_id: (int) | None = None,
    ) -> (Message) | None:
        """Send a group message only one user can see. None → fall back.

        Telegram restricts this to group/supergroup chats and does not
        guarantee delivery to offline users, so callers must treat a ``None``
        result as "send normally instead".
        """
        if not self.supports(FEATURE_EPHEMERAL):
            return None
        # sendMessage is already typed by PTB, so the 10.3 parameters ride
        # along via api_kwargs — that keeps rate limiting and Defaults intact.
        # Bot API 10.3 replaces the old top-level fields with this object.
        parameters: ObjectMap = {"receiver_user_id": receiver_user_id}
        if callback_query_id:
            parameters["callback_query_id"] = callback_query_id
        extra: ObjectMap = {"ephemeral_message_parameters": parameters}
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                message_thread_id=message_thread_id,
                api_kwargs=extra,
            )
        except Exception as error:  # noqa: BLE001 - classified, never re-raised
            self._handle_error(FEATURE_EPHEMERAL, error)
            return None


# Module-level singleton; capability state is per process.
rich = RichMessenger()
