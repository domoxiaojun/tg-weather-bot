from core.contexts import BotContext
from typing import final
from datetime import datetime
from html import escape


from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from collections.abc import Sequence
from domain.payloads import as_object, text_value, optional_text
from telegram.constants import ChatMemberStatus, ChatType, ParseMode

from core.config import settings
from domain.subscriptions import (
    ChatData, Subscription, SubscriptionKind, RainLevel, add_subscription, find_subscription,
    get_subscription, list_subscriptions, new_subscription, remove_subscription,
)
from core.handlers.common import BotDependencies
from core.handlers.messages import send_personal_text, topic_id
from services.telegram_rich import FEATURE_SEND, RichBlock, bold, bullet_list, heading, paragraph, rich
from services.telegram_rich import footer as footer_block
from core.scheduler import (
    DEFAULT_DAILY_BRIEF_TIME,
    RAIN_LEVELS,
    parse_brief_time,
    parse_rain_level,
    rain_level_label,
    zone_for,
)
from utils.formatter import callback_location_token, styled_button
from utils.schedule_times import is_within_quiet_hours, parse_quiet_hours


def display_timezone(tz_name: (str) | None = None) -> str:
    """Human label for the timezone a push will actually use."""
    effective = tz_name or settings.timezone
    return "北京时间" if effective == "Asia/Shanghai" else str(effective)


def rain_alert_expectation(tz_name: (str) | None = None, include_manage: bool = True) -> str:
    """One-line expectation for what a rain subscription actually does.

    ``include_manage=False`` drops the trailing command hint — used when the
    text sits on a card that already carries the management buttons.
    """
    _ = tz_name  # The quiet-hours rule is expressed in each subscription's local time.
    quiet = parse_quiet_hours(settings.rain_alert_quiet_hours)
    text = "即将下雨时会提醒你一次；雨过之后再次降雨才会重新提醒"
    if quiet:
        (start_h, start_m), (end_h, end_m) = quiet
        text += f"（{start_h:02d}:{start_m:02d}-{end_h:02d}:{end_m:02d} 当地时间免打扰）"
    if settings.enable_alert_push:
        exempt = "、".join(sorted(settings.alert_exempt_levels))
        text += f"；同时会推送官方灾害预警{f'（{exempt}预警不受免打扰限制）' if exempt else ''}"
    return f"{text}。管理订阅：/rain_my" if include_manage else f"{text}。"


def subscription_limit_reached(subs: Sequence[object]) -> bool:
    return len(subs) >= settings.max_subscriptions_per_chat


def subscription_limit_message(manage_command: str) -> str:
    return (
        f"❌ 每个聊天最多订阅 {settings.max_subscriptions_per_chat} 个城市。\n"
        + f"先通过 {manage_command} 取消一个，再重新订阅。"
    )


def subscription_limit_keyboard(kind: SubscriptionKind) -> InlineKeyboardMarkup:
    """Limit refusals still hand over the management card in one tap."""
    return InlineKeyboardMarkup([[
        styled_button("🗂 管理订阅", callback_data=f"submy|{kind}")
    ]])


DEFAULT_DAILY_BRIEF_TIME_HINT = f"默认每天 {DEFAULT_DAILY_BRIEF_TIME} 推送，点下方时间按钮可改。"

# Quick-pick times for the daily-brief card. Anything else still works via
# /daily_sub 城市 HH:MM — the buttons cover the common cases, not all of them.
DAILY_TIME_PRESETS = ("06:30", "07:00", "07:30", "08:00")

_CARD_TITLES = {"daily": "📅 我的早安订阅", "rain": "🔔 我的降雨提醒"}
_CARD_HINTS = {
    "daily": "点时间即改推送时间；其他时间：/daily_sub 城市 HH:MM",
    "rain": " ｜ ".join(f"{label}＝{hint}" for label, _r, _p, hint in RAIN_LEVELS.values()),
}


def _subscription_rows(chat_data: ChatData, kind: SubscriptionKind) -> list[tuple[str, str]]:
    """Per-city (location, plain-text detail) pairs shared by HTML and rich views."""
    rows: list[tuple[str, str]] = []
    for record in list_subscriptions(chat_data, kind):
        location = record["location"]
        zone = record["timezone"]
        if kind == "daily":
            brief_time = record["daily_time"]
            detail = f"每天 {brief_time}（{display_timezone(zone)}）"
        else:
            level = record["rain_level"]
            parts = [rain_level_label(level)]
            last = record["last_rain_alert"]
            if last is not None:
                last = last.astimezone(zone_for(zone))
            parts.append(f"上次提醒 {last.strftime('%m-%d %H:%M')}" if last else "尚未提醒过")
            if _in_quiet_hours(zone):
                parts.append("当前免打扰中")
            detail = " · ".join(parts)
        rows.append((location, detail))
    return rows


def _subscription_keyboard_rows(chat_data: ChatData, kind: SubscriptionKind) -> list[list[InlineKeyboardButton]]:
    """Stable IDs keep callbacks within Telegram's 64-byte limit."""
    keyboard_rows: list[list[InlineKeyboardButton]] = []
    for record in list_subscriptions(chat_data, kind):
        location, subscription_id = record["location"], record["id"]
        if kind == "daily":
            current = record["daily_time"]
            keyboard_rows.append([
                styled_button(
                    ("✅ " if preset == current else "") + preset,
                    style="success" if preset == current else None,
                    callback_data=f"dtime2|{subscription_id}|{preset}",
                )
                for preset in DAILY_TIME_PRESETS
            ])
        else:
            current = record["rain_level"]
            keyboard_rows.append([
                styled_button(
                    ("✅ " if current == key else "") + label,
                    style="success" if current == key else None,
                    callback_data=f"lvl2|{subscription_id}|{key}",
                )
                for key, (label, _rate, _pop, _hint) in RAIN_LEVELS.items()
            ])
        keyboard_rows.append([
            styled_button(f"❌ 取消 {location}", style="danger", callback_data=f"unsub2|{kind}|{subscription_id}")
        ])
    keyboard_rows.append(_card_footer_row(chat_data, kind))
    return keyboard_rows


def _card_footer_row(chat_data: ChatData, kind: SubscriptionKind) -> list[InlineKeyboardButton]:
    """Flip to the sibling card, plus one-tap subscribe for the last queried city."""
    other = "daily" if kind == "rain" else "rain"
    row = [
        styled_button(
            "📅 早安订阅" if other == "daily" else "🔔 降雨订阅",
            callback_data=f"subview|{other}",
        )
    ]
    add = _add_city_button(chat_data, kind)
    if add is not None:
        row.append(add)
    return row


def _add_city_button(chat_data: ChatData, kind: SubscriptionKind) -> InlineKeyboardButton | None:
    """➕ button for the city the user queried last, if it is not covered yet."""
    last = as_object(chat_data.get("last_location"))
    name = text_value(last.get("name"))
    if not name:
        return None
    subs = [item["location"] for item in list_subscriptions(chat_data, kind)]
    if subscription_limit_reached(subs):
        return None
    target = name.casefold()
    for existing in subs:
        head = existing.casefold()
        if head == target or head.split(",")[0].strip() == target:
            return None
    token = callback_location_token(name, optional_text(last.get("coords")))
    action = "dsub" if kind == "daily" else "sub"
    return styled_button(f"➕ 订阅{name}", callback_data=f"{action}|{token}")


def render_subscription_list(chat_data: ChatData, kind: SubscriptionKind) -> tuple[str | None, InlineKeyboardMarkup | None]:
    """Build (HTML text, keyboard) for a subscription card.

    kind: 'daily' or 'rain'. Returns (None, None) when the list is empty.
    """
    rows = _subscription_rows(chat_data, kind)
    if not rows:
        return None, None

    icon, _, title = _CARD_TITLES[kind].partition(" ")
    lines = [f"{icon} <b>{title}</b>："]
    for location, detail in rows:
        lines.append(f"• <b>{escape(location)}</b>\n  {escape(detail)}")
    lines.append(f"\n{escape(_CARD_HINTS[kind])}")
    return "\n".join(lines), InlineKeyboardMarkup(_subscription_keyboard_rows(chat_data, kind))


def build_subscription_blocks(chat_data: ChatData, kind: SubscriptionKind, prefix: (str) | None = None) -> list[RichBlock]:
    """Rich-card version of the same list; keyboard comes from the HTML path."""
    rows = _subscription_rows(chat_data, kind)
    blocks: list[RichBlock] = []
    if prefix:
        blocks.append(paragraph(prefix))
    blocks.append(heading(_CARD_TITLES[kind], size=4))
    blocks.append(bullet_list([
        [paragraph([bold(location)]), paragraph(detail)] for location, detail in rows
    ]))
    blocks.append(footer_block(_CARD_HINTS[kind]))
    return blocks


def render_empty_card(chat_data: ChatData, kind: SubscriptionKind) -> tuple[str, InlineKeyboardMarkup]:
    """Empty state that still offers a way forward instead of a dead end."""
    button = "📅 早安简报" if kind == "daily" else "🔔 降雨提醒"
    what = "早安简报" if kind == "daily" else "降雨提醒"
    text = (
        f"📭 还没有{what}订阅。\n"
        + f"先查一次天气（直接发城市名，如「北京」），然后点卡片上的「{button}」即可。"
    )
    rows: list[list[InlineKeyboardButton]] = []
    add = _add_city_button(chat_data, kind)
    if add is not None:
        rows.append([add])
    rows.append([
        *_card_footer_row(chat_data, kind)[:1],  # switch button only
        styled_button("📖 怎么订阅", callback_data="help|push"),
    ])
    return text, InlineKeyboardMarkup(rows)


def build_empty_subscription_blocks(kind: SubscriptionKind, prefix: (str) | None = None) -> list[RichBlock]:
    """Rich empty state for private subscription cards."""
    what = "早安简报" if kind == "daily" else "降雨提醒"
    button = "📅 早安简报" if kind == "daily" else "🔔 降雨提醒"
    blocks: list[RichBlock] = []
    if prefix:
        blocks.append(paragraph(prefix))
    blocks.extend([
        heading(f"📭 暂无{what}订阅", size=4),
        paragraph(f"先查一次天气（直接发城市名，如「北京」），然后点天气卡片上的「{button}」。"),
        footer_block("可用下方按钮切换订阅类型或查看订阅方法"),
    ])
    return blocks


async def can_manage_group_subscription(
    update: Update,
    context: BotContext,
    record: Subscription | None = None,
    *,
    creating: bool = False,
) -> bool:
    """Enforce ``GROUP_SUBSCRIPTION_POLICY`` for shared group subscriptions."""
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or chat.type == ChatType.PRIVATE:
        return True
    policy = settings.group_subscription_policy
    if policy == "all":
        return True
    if user is None:
        return False
    if settings.super_admin_id and user.id == settings.super_admin_id:
        return True
    if policy == "admin_or_creator":
        if creating:
            return True
        if record is not None:
            creator = record.get("created_by")
            # Legacy records have no creator recorded; keep them editable.
            if creator is None or creator == user.id:
                return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
    except Exception:
        # When admin lookup is unavailable (e.g. anonymous/restricted contexts),
        # fail closed for admin_only and fail open only for legacy creation.
        return False


async def send_subscription_card(update: Update, context: BotContext, kind: SubscriptionKind, *, prefix: str | None = None) -> Message | None:
    """Send the subscription card: rich blocks in private chats, HTML fallback.

    Group chats keep the ephemeral text path so personal bookkeeping does not
    spam everyone. ``prefix`` is plain text (confirmation line above the card).
    """
    if context.chat_data is None:
        return None
    text, keyboard = render_subscription_list(context.chat_data, kind)
    chat = update.effective_chat
    thread = topic_id(update)
    if text is None:
        empty_text, empty_keyboard = render_empty_card(context.chat_data, kind)
        if chat is not None and chat.type == ChatType.PRIVATE and rich.supports(FEATURE_SEND):
            sent = await rich.send_rich(
                context.bot,
                chat.id,
                blocks=build_empty_subscription_blocks(kind, prefix=prefix),
                message_thread_id=thread,
                reply_markup=empty_keyboard,
            )
            if sent is not None:
                return sent
        combined = f"{prefix}\n\n{empty_text}" if prefix else empty_text
        return await send_personal_text(update, context, combined, message_thread_id=thread, reply_markup=empty_keyboard)

    if chat is not None and chat.type == ChatType.PRIVATE and rich.supports(FEATURE_SEND):
        blocks = build_subscription_blocks(context.chat_data, kind, prefix=prefix)
        sent = await rich.send_rich(
            context.bot, chat.id, blocks=blocks, message_thread_id=thread, reply_markup=keyboard
        )
        if sent is not None:
            return sent

    combined = f"{escape(prefix)}\n\n{text}" if prefix else text
    return await send_personal_text(
        update, context, combined, parse_mode=ParseMode.HTML, message_thread_id=thread, reply_markup=keyboard
    )


def _in_quiet_hours(tz_name: str | None) -> bool:
    """Whether this subscription's own timezone is inside the quiet window now.

    Shown in the list so a quiet night is not read as a broken bot.
    """
    window = parse_quiet_hours(settings.rain_alert_quiet_hours)
    if window is None:
        return False
    return is_within_quiet_hours(datetime.now(zone_for(tz_name)).time(), window)


def set_rain_level(chat_data: ChatData, subscription_id: str, level: str) -> str | None:
    """Change one rain subscription's sensitivity; returns the location or None."""
    record = get_subscription(chat_data, "rain", subscription_id)
    if record is None or level not in {"all", "normal", "heavy"}:
        return None
    from typing import cast
    record["rain_level"] = cast(RainLevel, level)
    return record["location"]


def set_daily_time(chat_data: ChatData, subscription_id: str, value: str) -> str | None:
    """Change one daily subscription's push time; returns the location or None."""
    record = get_subscription(chat_data, "daily", subscription_id)
    parsed = parse_brief_time(value)
    if record is None or parsed is None:
        return None
    record["daily_time"] = f"{parsed[0]:02d}:{parsed[1]:02d}"
    return record["location"]


def remove_subscription_entry(chat_data: ChatData, kind: SubscriptionKind, subscription_id: str) -> str | None:
    """Remove exactly the stable subscription identity; returns the removed name."""
    return remove_subscription(chat_data, kind, subscription_id)


@final
class SubscriptionHandlers:
    def __init__(self, deps: BotDependencies):
        self.deps = deps

    async def subscribe_location(
        self, update: Update, context: BotContext, raw: str,
        kind: SubscriptionKind, *, level: RainLevel | None = None,
        brief_time: str | None = None,
    ) -> None:
        from domain.locations import resolve_effective_location

        if context.chat_data is None:
            _ = await send_personal_text(update, context, "请在私聊或群组中管理订阅。")
            return
        try:
            geo = await self.deps.weather_service.qweather.get_geo_location(raw)
        except Exception:
            geo = None
        if not geo:
            _ = await send_personal_text(update, context, f"❌ 找不到城市：{raw}，请检查名称。")
            return
        resolved = resolve_effective_location(
            raw, geo, grid_distance_km=settings.grid_weather_distance_km,
            default_timezone=settings.timezone,
        )
        record = find_subscription(context.chat_data, kind, resolved.coords)
        if record is None:
            legacy = find_subscription(context.chat_data, kind, raw) or find_subscription(context.chat_data, kind, resolved.name)
            if legacy is not None and legacy["query"] == legacy["location"]:
                record = legacy
        existed = record is not None
        if not await can_manage_group_subscription(update, context, record, creating=not existed):
            _ = await send_personal_text(
                update,
                context,
                "⚠️ 仅群管理员或该订阅创建者可以修改本群共享订阅。",
            )
            return
        if record is None:
            if subscription_limit_reached(list_subscriptions(context.chat_data, kind)):
                _ = await send_personal_text(
                    update, context, subscription_limit_message(f"/{kind}_my"),
                    reply_markup=subscription_limit_keyboard(kind),
                )
                return
            user = update.effective_user
            record = new_subscription(
                kind,
                resolved.name,
                query=resolved.coords,
                timezone_name=resolved.timezone,
                created_by=user.id if user is not None else None,
            )
            add_subscription(context.chat_data, record)
        record["timezone"] = resolved.timezone
        record["query"] = resolved.coords
        record["thread_id"] = topic_id(update)
        if level is not None:
            record["rain_level"] = level
        if brief_time is not None:
            record["daily_time"] = brief_time
        verb = "已更新" if existed else "已订阅"
        if kind == "rain":
            prefix = f"✅ {verb} {record['location']} 的降雨提醒（{rain_level_label(record['rain_level'])}）。"
        else:
            prefix = f"✅ {verb} {record['location']} 的早安简报，每天 {record['daily_time']}（{display_timezone(record['timezone'])}）推送。"
        chat = update.effective_chat
        if update.callback_query and chat and chat.type != ChatType.PRIVATE:
            _ = await context.bot.send_message(chat_id=chat.id, text=prefix + "\n本群成员都会收到。", message_thread_id=record["thread_id"])
        else:
            _ = await send_subscription_card(update, context, kind, prefix=prefix)

    async def daily_sub(self, update: Update, context: BotContext) -> None:
        args = list(context.args or [])
        if not args:
            _ = await send_subscription_card(update, context, "daily", prefix="订阅新城市：/daily_sub 城市 [HH:MM]")
            return
        brief_time = None
        if len(args) >= 2 and (parsed := parse_brief_time(args[-1])) is not None:
            brief_time = f"{parsed[0]:02d}:{parsed[1]:02d}"
            _ = args.pop()
        await self.subscribe_location(update, context, " ".join(args), "daily", brief_time=brief_time)

    async def rain_sub(self, update: Update, context: BotContext) -> None:
        args = list(context.args or [])
        if not args:
            _ = await send_subscription_card(update, context, "rain", prefix="订阅新城市：/rain_sub 城市 [档位]")
            return
        level = parse_rain_level(args[-1]) if len(args) >= 2 else None
        if level:
            _ = args.pop()
        await self.subscribe_location(update, context, " ".join(args), "rain", level=level)

    async def _unsubscribe(self, update: Update, context: BotContext, kind: SubscriptionKind) -> None:
        if not context.args or context.chat_data is None:
            _ = await send_subscription_card(update, context, kind, prefix="点对应城市的取消按钮即可。")
            return
        location = " ".join(context.args).strip()
        record = find_subscription(context.chat_data, kind, location)
        if record is None:
            try:
                geo = await self.deps.weather_service.qweather.get_geo_location(location)
                if geo:
                    from domain.locations import resolve_effective_location
                    resolved = resolve_effective_location(location, geo, grid_distance_km=settings.grid_weather_distance_km, default_timezone=settings.timezone)
                    record = find_subscription(context.chat_data, kind, resolved.coords) or find_subscription(context.chat_data, kind, resolved.name)
            except Exception:
                pass
        if record is None:
            prefix = f"你没有订阅 {location}，当前订阅如下："
        elif not await can_manage_group_subscription(update, context, record):
            _ = await send_personal_text(
                update,
                context,
                "⚠️ 仅群管理员或该订阅创建者可以取消本群共享订阅。",
            )
            return
        else:
            removed = remove_subscription(context.chat_data, kind, record["id"])
            prefix = f"✅ 已取消 {removed} 的订阅。"
        _ = await send_subscription_card(update, context, kind, prefix=prefix)

    async def daily_unsub(self, update: Update, context: BotContext) -> None:
        await self._unsubscribe(update, context, "daily")

    async def rain_unsub(self, update: Update, context: BotContext) -> None:
        await self._unsubscribe(update, context, "rain")

    async def daily_my(self, update: Update, context: BotContext) -> None:
        _ = await send_subscription_card(update, context, "daily")

    async def rain_my(self, update: Update, context: BotContext) -> None:
        _ = await send_subscription_card(update, context, "rain")
