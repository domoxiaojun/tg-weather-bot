"""Options supported by this app's Telegram send helpers."""
from typing import TypedDict

from telegram import ForceReply, InlineKeyboardMarkup, LinkPreviewOptions, ReplyKeyboardMarkup, ReplyKeyboardRemove

type ReplyMarkup = InlineKeyboardMarkup | ReplyKeyboardMarkup | ReplyKeyboardRemove | ForceReply


class MessageOptions(TypedDict, total=False):
    parse_mode: str | None
    reply_markup: ReplyMarkup | None
    message_thread_id: int | None
    disable_notification: bool


class TextOptions(MessageOptions, total=False):
    disable_web_page_preview: bool
    link_preview_options: LinkPreviewOptions | None


class PhotoOptions(MessageOptions, total=False):
    caption: str | None
