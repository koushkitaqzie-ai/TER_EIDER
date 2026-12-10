"""Router and interactive handlers for the CTS v4.2 Telegram bot (`alert_worker`).

Security & Ordering Guarantees:
1. Router-level filter (Rules 1 & 7): Every update MUST originate from a
   `private` chat (`chat.type == "private"`) AND `from.id in admin_ids`.
   Any other user or group chat is silently ignored with zero response.
2. Strict handler registration order (Rule 8):
   (1) Document/file handlers -> (2) CallbackQuery handlers ->
   (3) Slash commands (`/start`, `/menu`, ...) -> (4) Free-text input handler.
3. Explicit confirmation (Rule 5 & 21): Changing `PaperPlan` status (`running`,
   `paused`, `stopped`) NEVER happens in one click; `pl:ask:*` renders a
   two-step confirmation (`✅ تأیید نهایی` / `❌ انصراف`) and `pl:do:*` performs
   an atomic `SELECT ... FOR UPDATE` state transition + `AuditLog` entry.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, monitor, reporter, watchlist
from app.bot.config import redact_secrets
from app.bot.formatting import (
    DISPLAY_TZ_MODES,
    REPORT_CONTENT_LABELS,
    REPORT_CONTENT_MODES,
    TEHRAN_TZ,
    display_tz_label,
    esc,
    fmt_decimal,
    fmt_interval_fa,
    fmt_ts,
    parse_report_interval,
    parse_report_start,
    plan_status_label,
)
from app.bot.telegram_client import TelegramClient, TelegramMessageResult, TelegramTransportError
from app.core.constants import API_VERSION, LIVE_TRADING_SUPPORTED, PlanStatus
from app.models.audit import AuditLog
from app.models.bot import LiveWindowState, SentAlert, WatchlistItem
from app.models.live import PaperPlan
from app.services import paper_service

log = logging.getLogger("cts.alert.router")

PLAN_TRANSITIONS: dict[str, set[str]] = {
    PlanStatus.DRAFT.value: {PlanStatus.RUNNING.value, PlanStatus.STOPPED.value},
    PlanStatus.RUNNING.value: {PlanStatus.PAUSED.value, PlanStatus.STOPPED.value},
    PlanStatus.PAUSED.value: {PlanStatus.RUNNING.value, PlanStatus.STOPPED.value},
    PlanStatus.HALTED.value: {PlanStatus.PAUSED.value, PlanStatus.STOPPED.value},
    PlanStatus.STOPPED.value: set(),
}


@dataclass(frozen=True)
class UpdateContext:
    chat_id: int
    user_id: int
    message_id: int | None
    callback_query_id: str | None
    raw_update: dict[str, Any]


CallbackHandler = Callable[
    [AsyncSession, TelegramClient, UpdateContext, str],
    Awaitable[None],
]
CommandHandler = Callable[
    [AsyncSession, TelegramClient, UpdateContext, str],
    Awaitable[None],
]
DocumentHandler = Callable[
    [AsyncSession, TelegramClient, UpdateContext, dict[str, Any]],
    Awaitable[None],
]
TextHandler = Callable[
    [AsyncSession, TelegramClient, UpdateContext, str],
    Awaitable[None],
]


class BotRouter:
    """Explicitly ordered dispatcher: Document -> CallbackQuery -> Command -> Text."""

    HANDLER_ORDER = ("document", "callback_query", "command", "free_text")

    def __init__(self, admin_ids: frozenset[int]) -> None:
        self.admin_ids = admin_ids
        self.document_handlers: list[DocumentHandler] = []
        self.callback_exact: dict[str, CallbackHandler] = {}
        self.callback_prefixes: list[tuple[str, CallbackHandler]] = []
        self.command_handlers: dict[str, CommandHandler] = {}
        self.text_handlers: list[TextHandler] = []

    def on_document(self, fn: DocumentHandler) -> DocumentHandler:
        self.document_handlers.append(fn)
        return fn

    def on_callback(
        self, pattern: str, *, prefix: bool = False
    ) -> Callable[[CallbackHandler], CallbackHandler]:
        def decorator(fn: CallbackHandler) -> CallbackHandler:
            if prefix:
                if any(existing == pattern for existing, _ in self.callback_prefixes):
                    raise ValueError(f"duplicate callback prefix registered: {pattern}")
                self.callback_prefixes.append((pattern, fn))
            else:
                if pattern in self.callback_exact:
                    raise ValueError(f"duplicate callback key registered: {pattern}")
                self.callback_exact[pattern] = fn
            return fn

        return decorator

    def on_command(self, command: str) -> Callable[[CommandHandler], CommandHandler]:
        norm = command.lstrip("/").lower()

        def decorator(fn: CommandHandler) -> CommandHandler:
            if norm in self.command_handlers:
                raise ValueError(f"duplicate command registered: /{norm}")
            self.command_handlers[norm] = fn
            return fn

        return decorator

    def on_text(self, fn: TextHandler) -> TextHandler:
        self.text_handlers.append(fn)
        return fn

    def is_authorized_private(self, update: dict[str, Any]) -> UpdateContext | None:
        """Router-level private chat + admin whitelist gate (Rules 1 & 7)."""
        if "callback_query" in update:
            cq = update["callback_query"]
            sender = cq.get("from") or {}
            msg = cq.get("message") or {}
            chat = msg.get("chat") or {}
            user_id = sender.get("id")
            chat_id = chat.get("id")
            if (
                chat.get("type") != "private"
                or not isinstance(user_id, int)
                or user_id not in self.admin_ids
                or not isinstance(chat_id, int)
            ):
                return None
            return UpdateContext(
                chat_id=chat_id,
                user_id=user_id,
                message_id=msg.get("message_id"),
                callback_query_id=str(cq.get("id", "")),
                raw_update=update,
            )

        if "message" in update:
            msg = update["message"]
            sender = msg.get("from") or {}
            chat = msg.get("chat") or {}
            user_id = sender.get("id")
            chat_id = chat.get("id")
            if (
                chat.get("type") != "private"
                or not isinstance(user_id, int)
                or user_id not in self.admin_ids
                or not isinstance(chat_id, int)
            ):
                return None
            return UpdateContext(
                chat_id=chat_id,
                user_id=user_id,
                message_id=msg.get("message_id"),
                callback_query_id=None,
                raw_update=update,
            )

        return None

    def resolve_callback(self, data: str) -> CallbackHandler | None:
        if data in self.callback_exact:
            return self.callback_exact[data]
        for prefix, fn in self.callback_prefixes:
            if data.startswith(prefix):
                return fn
        return None

    async def dispatch(
        self,
        session: AsyncSession,
        tg: TelegramClient,
        update: dict[str, Any],
    ) -> bool:
        ctx = self.is_authorized_private(update)
        if ctx is None:
            # Rule 1 & 7: silent drop for any non-admin or non-private chat
            return False

        await monitor.ensure_chat_state(session, ctx.chat_id)

        # Stage 1: Document handlers
        msg = update.get("message")
        if isinstance(msg, dict) and "document" in msg:
            for doc_fn in self.document_handlers:
                await doc_fn(session, tg, ctx, msg["document"])
            return True

        # Stage 2: CallbackQuery handlers
        cq = update.get("callback_query")
        if isinstance(cq, dict):
            data = str(cq.get("data") or "")
            cb_fn = self.resolve_callback(data)
            # Ack the press BEFORE any handler work: Telegram expires callback
            # queries in ~30s ("query is too old ..."), and a failed ack is
            # best-effort only — it must never take down the update loop or
            # spam the admin chat with transport errors.
            if ctx.callback_query_id:
                try:
                    if cb_fn is not None:
                        await tg.answer_callback_query(ctx.callback_query_id)
                    else:
                        await tg.answer_callback_query(
                            ctx.callback_query_id,
                            "این دکمه دیگر معتبر نیست.",
                        )
                except TelegramTransportError as exc:
                    log.warning("callback ack failed: %s", exc.message)
            if cb_fn is not None:
                await cb_fn(session, tg, ctx, data)
                return True
            return False

        # Stage 3: Slash command handlers
        if isinstance(msg, dict) and isinstance(msg.get("text"), str):
            text_in = msg["text"].strip()
            if text_in.startswith("/"):
                cmd_token = text_in.split()[0][1:].split("@")[0].lower()
                arg_text = text_in[len(text_in.split()[0]) :].strip()
                cmd_fn = self.command_handlers.get(cmd_token)
                if cmd_fn is not None:
                    await cmd_fn(session, tg, ctx, arg_text)
                    return True
                # Unknown command -> show main menu cleanly
                await _send_main_menu(session, tg, ctx, edit=False)
                return True

            # Stage 4: Free-text handlers
            for txt_fn in self.text_handlers:
                await txt_fn(session, tg, ctx, text_in)
            return True

        return False


TELEGRAM_TEXT_LIMIT = 3900
# Telegram caps messages at 4096 UTF-16 units; HTML tags and Persian
# characters inflate counts, so stay well below the cap when chunking.


async def _send_chunked(
    tg: TelegramClient,
    ctx: UpdateContext,
    text_html: str,
    reply_markup: dict[str, Any] | None,
) -> int:
    """Send `text_html` as one or more messages split on line boundaries.

    An over-limit send raises TelegramTransportError ("message is too
    long") that the update loop only logs - the press then looks dead to
    the user. Chunking keeps long reports (rejections, exports) and
    fallback sends deliverable; only the last chunk carries the keyboard.
    """
    chunks: list[str] = []
    current = ""
    for line in text_html.split("\n"):
        candidate = line if not current else current + "\n" + line
        if len(candidate) > TELEGRAM_TEXT_LIMIT and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    if not chunks:
        chunks = [text_html]
    last_id = 0
    for index, chunk in enumerate(chunks):
        markup = reply_markup if index == len(chunks) - 1 else None
        res = await tg.send_message(ctx.chat_id, chunk, reply_markup=markup)
        last_id = res.message_id
    return last_id


async def _reply_or_edit(
    tg: TelegramClient,
    ctx: UpdateContext,
    text_html: str,
    reply_markup: dict[str, Any] | None = None,
    *,
    edit: bool = True,
) -> int:
    if edit and ctx.message_id is not None and len(text_html) <= TELEGRAM_TEXT_LIMIT:
        try:
            res = await tg.edit_message_text(
                ctx.chat_id,
                ctx.message_id,
                text_html,
                reply_markup=reply_markup,
            )
            return res.message_id
        except TelegramTransportError as exc:
            # "message is not modified" is normalized inside the client;
            # any other edit failure (message deleted / too old) falls
            # back to a fresh send instead of dying silently.
            log.warning("edit_message_text failed (%s); sending new message", exc.message)
    return await _send_chunked(tg, ctx, text_html, reply_markup)


async def _clear_input_mode(session: AsyncSession, chat_id: int) -> LiveWindowState:
    state = await monitor.ensure_chat_state(session, chat_id)
    state.awaiting_input = None
    state.pending_payload = {}
    return state


async def _send_main_menu(
    session: AsyncSession,
    tg: TelegramClient,
    ctx: UpdateContext,
    *,
    edit: bool = True,
) -> None:
    await _clear_input_mode(session, ctx.chat_id)
    snap = await reporter.compute_performance(session)
    q = esc(snap.quote_asset)
    body = (
        f"🤖 <b>ربات پایش و کنترل CTS v{esc(API_VERSION)} (محیط PAPER)</b>\n\n"
        f"💎 سرمایه کل فعلی: <code>{fmt_decimal(snap.current_equity)}</code> {q}\n"
        f"📊 سود/زیان خالص: <code>{fmt_decimal(snap.net_pnl, signed=True)}</code> {q}\n"
        f"🔒 معامله واقعی صرافی: <b>غیرفعال</b> (<code>LIVE_TRADING_SUPPORTED=False</code>)\n\n"
        "لطفاً یکی از بخش‌های زیر را انتخاب کنید:"
    )
    await _reply_or_edit(tg, ctx, body, keyboards.main_menu_kb(), edit=edit)


def _parse_custom_range(raw: str) -> tuple[datetime, datetime] | None:
    """Parse `YYYY-MM-DD HH:MM .. YYYY-MM-DD HH:MM` or `YYYY-MM-DD تا YYYY-MM-DD`."""
    normalized = raw.replace("تا", "..").replace("to", "..").replace("—", "..")
    if ".." not in normalized:
        return None
    left, right = [p.strip() for p in normalized.split("..", 1)]
    formats = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    for fmt in formats:
        if start_dt is None:
            try:
                start_dt = datetime.strptime(left, fmt).replace(tzinfo=UTC)
            except ValueError:
                pass
        if end_dt is None:
            try:
                parsed_end = datetime.strptime(right, fmt).replace(tzinfo=UTC)
                if fmt == "%Y-%m-%d":
                    parsed_end = parsed_end + timedelta(hours=23, minutes=59, seconds=59)
                end_dt = parsed_end
            except ValueError:
                pass
    if start_dt is None or end_dt is None or start_dt > end_dt:
        return None
    return start_dt, end_dt


def _parse_wallet_amount(raw: str) -> Decimal | None:
    """Parse a positive USDT amount typed by the owner (`50`, `$1,250.5`, `75 USDT`)."""
    cleaned = raw.strip().replace("$", "").replace(",", "").replace("USDT", "").replace("usdt", "").strip()
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0 or value > Decimal("10000000"):
        return None
    return value


_REPORT_INTERVAL_PROMPT = (
    "⏱ <b>بازهٔ ارسال گزارش دوره‌ای</b>\n\n"
    "یک عدد صحیح بین <code>۱</code> تا <code>۱۰۰۸۰</code> وارد کنید (به دقیقه):\n"
    "• <code>5</code> = هر ۵ دقیقه | <code>60</code> = هر ۱ ساعت | <code>720</code> = هر ۱۲ ساعت\n"
    "• <code>1440</code> = هر ۱ روز | <code>3600</code> = هر ۲ روز و ۱۲ ساعت\n\n"
    "در صورت ورود نامعتبر، همین صفحه با پیام خطا باقی می‌ماند."
)

_REPORT_START_PROMPT = (
    "🕐 <b>ساعت شروع حلقهٔ گزارش</b>\n\n"
    "قالب ۲۴ ساعته <code>HH:MM</code> با مثال <code>16:55</code> یا <code>09:00</code>.\n"
    "فقط ساعت هم پذیرفته می‌شود: <code>16</code> ← 16:00 و <code>4</code> ← 04:00 "
    "(ساعت انتخاب‌شده صریحاً نمایش داده می‌شود تا ابهام صبح/عصر نماند).\n"
    "بازهٔ مجاز: <code>00:00</code> تا <code>23:59</code> (زمان داخلی سیستم: UTC)."
)


def _report_input_kb() -> dict[str, Any]:
    """Cancel / back buttons shown while a report-settings text input is pending."""
    return keyboards.kb(
        [
            [("❌ انصراف", "input:cancel")],
            [("⬅️ بازگشت به تنظیمات گزارش", "st:report")],
        ]
    )


def _report_settings_body(state: LiveWindowState) -> str:
    """Live status of the periodic-report settings (all display-only)."""
    mode_fa = "ارسال دوره‌ای" if state.report_5m_mode == "always" else "فقط هنگام سیگنال/تغییر"
    interval_fa = fmt_interval_fa(state.report_interval_minutes)
    try:
        hour_s, minute_s = state.report_start_time.split(":")
        start_dt = datetime.now(UTC).replace(hour=int(hour_s), minute=int(minute_s), second=0, microsecond=0)
        tehran = start_dt.astimezone(TEHRAN_TZ).strftime("%H:%M")
    except (ValueError, AttributeError):
        tehran = "--:--"
    start_line = f"<code>{esc(state.report_start_time)} UTC</code>"
    if state.display_tz == "tehran":
        start_line = f"<code>{tehran} تهران</code> (معادل UTC: <code>{esc(state.report_start_time)}</code>)"
    elif state.display_tz == "both":
        start_line = f"<code>{esc(state.report_start_time)} UTC</code> | <code>{tehran} تهران</code>"
    content_fa = REPORT_CONTENT_LABELS.get(state.report_content, esc(state.report_content))
    status_fa = "متوقف ⏸️" if state.report_paused else "فعال ✅"
    return (
        "📊 <b>تنظیمات گزارش دوره‌ای / ۵ دقیقه‌ای</b>\n\n"
        f"• حالت ارسال: <b>{mode_fa}</b>\n"
        f"• بازه: <b>{interval_fa}</b> (<code>{state.report_interval_minutes}</code> دقیقه)\n"
        f"• ساعت شروع حلقه: {start_line}\n"
        f"• محتوای هر پیام: <b>{content_fa}</b>\n"
        f"• وضعیت: <b>{status_fa}</b>\n\n"
        "ℹ️ این تنظیمات فقط زمان و محتوای گزارش‌های تلگرام را تغییر می‌دهند؛ "
        "چرخهٔ معاملات، کندل‌ها، گاردها و حالت PAPER دست‌نخورده می‌مانند."
    )


def build_router(admin_ids: frozenset[int]) -> BotRouter:
    router = BotRouter(admin_ids)

    # =========================================================================
    # 1. DOCUMENT HANDLER (Settings / Watchlist JSON restore acknowledgment)
    # =========================================================================
    @router.on_document
    async def handle_document(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        doc: dict[str, Any],
    ) -> None:
        fname = esc(doc.get("file_name", "document"))
        await _clear_input_mode(session, ctx.chat_id)
        await tg.send_message(
            ctx.chat_id,
            f"📥 فایل <code>{fname}</code> دریافت شد.\n"
            "برای حفظ امنیت مرز شبکه، تغییر مستقیم پایگاه‌داده از طریق فایل غیرفعال است؛ "
            "از منوی دیده‌بان یا تنظیمات برای مدیریت موارد استفاده کنید.",
            reply_markup=keyboards.main_menu_kb(),
        )

    # =========================================================================
    # 2. CALLBACK QUERY HANDLERS (5 Main Menus + Submenus + Confirmations)
    # =========================================================================
    @router.on_callback("nav:main")
    async def cb_nav_main(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        await _send_main_menu(session, tg, ctx, edit=True)

    @router.on_callback("nav:watch")
    async def cb_nav_watch(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        await _clear_input_mode(session, ctx.chat_id)
        items = await watchlist.ensure_default_watchlist(session)
        active_cnt = sum(1 for i in items if i.status == "active")
        body = (
            "📡 <b>بخش ۱: دیده‌بان هوشمند و سیگنال‌ها</b>\n\n"
            f"تعداد کل ارزهای دیده‌بان: <code>{len(items)}</code> "
            f"(فعال: <code>{active_cnt}</code>)\n"
            "هر ۵ دقیقه ارزهای فعال در ۴ افق زمانی "
            "(<code>ultra_short</code>, <code>short</code>, <code>mid</code>, <code>long</code>) "
            "بررسی می‌شوند."
        )
        await _reply_or_edit(tg, ctx, body, keyboards.watch_menu_kb(), edit=True)

    @router.on_callback("wl:list")
    async def cb_wl_list(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        items = await watchlist.ensure_default_watchlist(session)
        lines = ["👁 <b>فهرست دیده‌بان فعلی</b>\n"]
        for idx, item in enumerate(items, start=1):
            st_icon = "🟢 فعال" if item.status == "active" else "⏸ متوقف موقت"
            def_tag = " (پیش‌فرض)" if item.is_default else ""
            lines.append(f"{idx}. <b>{esc(item.symbol)}</b> — {st_icon}{def_tag}")
        await _reply_or_edit(tg, ctx, "\n".join(lines), keyboards.watch_menu_kb(), edit=True)

    @router.on_callback("wl:scan")
    async def cb_wl_scan(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        rows, has_sig = await reporter.scan_watchlist(session)
        report_html = reporter.render_5m_scan_report(
            rows, has_sig, compact_when_idle=False, display_tz=state.display_tz
        )
        await _reply_or_edit(tg, ctx, report_html, keyboards.watch_menu_kb(), edit=True)

    @router.on_callback("wl:add_prompt")
    async def cb_wl_add_prompt(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.awaiting_input = "watchlist_add"
        state.pending_payload = {}
        body = (
            "➕ <b>افزودن ارز به دیده‌بان</b>\n\n"
            "نام یا نماد ارز مورد نظر را ارسال کنید "
            "(مثال: <code>solana</code> یا <code>SOL</code> یا <code>SOL/USDT</code> یا <code>سولانا</code>):"
        )
        await _reply_or_edit(
            tg,
            ctx,
            body,
            keyboards.kb(
                [
                    [("❌ انصراف", "input:cancel"), ("📋 فهرست ۲۰ ارز", "wl:base20:0")],
                    [("⬅️ بازگشت به دیده‌بان", "nav:watch")],
                ]
            ),
            edit=True,
        )

    @router.on_callback("wl:base20:", prefix=True)
    async def cb_wl_base20(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        page_str = data.split(":")[-1]
        page = int(page_str) if page_str.isdigit() else 0
        items = await watchlist.ensure_default_watchlist(session)
        by_sym = {i.symbol: i.status for i in items}
        body = (
            "📋 <b>فهرست استاندارد ۲۰ ارز مبنا</b>\n"
            "با لمس هر ارز، به دیده‌بان فعال اضافه (یا در صورت مکث، فعال) می‌شود:"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.base20_kb(by_sym, page), edit=True)

    @router.on_callback("wl:pick:", prefix=True)
    async def cb_wl_pick(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        symbol = keyboards.decode_sym(data[len("wl:pick:") :])
        await _clear_input_mode(session, ctx.chat_id)
        item = await watchlist.add_or_activate_symbol(session, symbol)
        items = await watchlist.ensure_default_watchlist(session)
        by_sym = {i.symbol: i.status for i in items}
        body = (
            f"✅ ارز <b>{esc(item.symbol)}</b> در دیده‌بان <b>فعال</b> شد.\n\n"
            "می‌توانید ارز دیگری انتخاب کنید یا به منوی دیده‌بان بازگردید:"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.base20_kb(by_sym, 0), edit=True)

    @router.on_callback("wl:manage")
    async def cb_wl_manage(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        items = await watchlist.ensure_default_watchlist(session)
        body = (
            "⏸ <b>مدیریت وضعیت ارزهای دیده‌بان</b>\n"
            "هر ارز را می‌توانید موقتاً مکث، مجدداً فعال یا از دیده‌بان حذف کنید:"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.watchlist_manage_kb(items), edit=True)

    @router.on_callback("wl:toggle:", prefix=True)
    async def cb_wl_toggle(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        symbol = keyboards.decode_sym(data[len("wl:toggle:") :])
        row = (
            await session.execute(select(WatchlistItem).where(WatchlistItem.symbol == symbol))
        ).scalar_one_or_none()
        if row is not None:
            row.status = "paused" if row.status == "active" else "active"
            await session.flush()
        items = list(
            (
                await session.execute(
                    select(WatchlistItem).order_by(WatchlistItem.display_order, WatchlistItem.symbol)
                )
            )
            .scalars()
            .all()
        )
        await _reply_or_edit(
            tg,
            ctx,
            f"🔄 وضعیت <b>{esc(symbol)}</b> به‌روزرسانی شد.",
            keyboards.watchlist_manage_kb(items),
            edit=True,
        )

    @router.on_callback("wl:remove:", prefix=True)
    async def cb_wl_remove(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        symbol = keyboards.decode_sym(data[len("wl:remove:") :])
        await session.execute(delete(WatchlistItem).where(WatchlistItem.symbol == symbol))
        await session.flush()
        items = list(
            (
                await session.execute(
                    select(WatchlistItem).order_by(WatchlistItem.display_order, WatchlistItem.symbol)
                )
            )
            .scalars()
            .all()
        )
        await _reply_or_edit(
            tg,
            ctx,
            f"🗑 ارز <b>{esc(symbol)}</b> از دیده‌بان حذف شد.",
            keyboards.watchlist_manage_kb(items),
            edit=True,
        )

    # --- Menu 2: Live Trades & Live Window ---
    @router.on_callback("nav:live")
    async def cb_nav_live(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        instant_txt = "روشن 🔔" if state.instant_trade_alerts else "خاموش 🔕"
        win_txt = "فعال 🟢" if state.live_window_active else "غیرفعال ⚪️"
        body = (
            "📊 <b>بخش ۲: معاملات زنده و پنجره زنده (PAPER)</b>\n\n"
            f"• وضعیت پنجره مانیتور زنده: <b>{win_txt}</b>\n"
            f"• اعلان تک‌معامله لحظه‌ای: <b>{instant_txt}</b>"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.live_menu_kb(state.instant_trade_alerts), edit=True)

    @router.on_callback("lv:open")
    async def cb_lv_open(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        now = datetime.now(UTC)
        state = await _clear_input_mode(session, ctx.chat_id)
        rendered = await reporter.render_live_window(session, now=now, display_tz=state.display_tz)
        msg_id = await _reply_or_edit(tg, ctx, rendered, keyboards.live_window_inline_kb(), edit=True)
        stable_lines = [ln for ln in rendered.splitlines() if not ln.startswith("🕒 آخرین بروزرسانی:")]
        state.live_message_id = msg_id
        state.live_window_active = True
        state.last_rendered_hash = hashlib.sha256("\n".join(stable_lines).encode("utf-8")).hexdigest()
        state.last_refreshed_at = now

    @router.on_callback("lv:refresh")
    async def cb_lv_refresh(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        now = datetime.now(UTC)
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        rendered = await reporter.render_live_window(session, now=now, display_tz=state.display_tz)
        target_msg_id = ctx.message_id or state.live_message_id
        res: TelegramMessageResult | None = None
        if target_msg_id is not None:
            try:
                res = await tg.edit_message_text(
                    ctx.chat_id,
                    target_msg_id,
                    rendered,
                    reply_markup=keyboards.live_window_inline_kb(),
                )
            except TelegramTransportError as exc:
                # The target may be media (e.g. an export document the user
                # pressed the button on) or gone. Fall back to a fresh
                # message and REPOINT live_message_id so later refreshes
                # heal instead of failing on the same id forever (this raw
                # edit was the source of the recorded "there is no text in
                # the message to edit" errors).
                log.warning(
                    "lv:refresh edit of %s failed (%s); sending new message",
                    target_msg_id,
                    exc.message,
                )
        if res is None:
            res = await tg.send_message(
                ctx.chat_id,
                rendered,
                reply_markup=keyboards.live_window_inline_kb(),
            )
        state.live_message_id = res.message_id
        stable_lines = [ln for ln in rendered.splitlines() if not ln.startswith("🕒 آخرین بروزرسانی:")]
        state.live_window_active = True
        state.last_rendered_hash = hashlib.sha256("\n".join(stable_lines).encode("utf-8")).hexdigest()
        state.last_refreshed_at = now

    @router.on_callback("lv:recent")
    async def cb_lv_recent(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        trades = await reporter.fetch_trades(session, limit=15)
        lines = ["🧾 <b>آخرین معاملات ثبت‌شده در بخش آزمایشی (PAPER)</b>\n"]
        if not trades:
            lines.append("هنوز هیچ معامله‌ای ثبت نشده است.")
        else:
            for idx, t in enumerate(trades, start=1):
                s_lbl = "🟢 خرید" if t.side == "BUY" else "🔴 فروش"
                pnl_part = (
                    f" | PnL: <code>{fmt_decimal(t.realized_pnl, signed=True)}</code>"
                    if t.realized_pnl is not None
                    else ""
                )
                lines.append(
                    f"{idx}. {s_lbl} <b>{esc(t.symbol)}</b> ({esc(t.horizon)})\n"
                    f"   قیمت: <code>{fmt_decimal(t.price, t.tick_size)}</code> | "
                    f"حجم: <code>{fmt_decimal(t.quantity, t.qty_step)}</code> | "
                    f"کارمزد: <code>{fmt_decimal(t.fee_quantity, default_places='0.0001')}</code>"
                    f"{pnl_part}\n"
                    f"   🕒 <code>{fmt_ts(t.filled_at, tz_mode=state.display_tz)}</code>"
                )
        await _reply_or_edit(
            tg,
            ctx,
            "\n".join(lines),
            keyboards.live_menu_kb(state.instant_trade_alerts),
            edit=True,
        )

    @router.on_callback("lv:toggle_instant")
    async def cb_lv_toggle_instant(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.instant_trade_alerts = not state.instant_trade_alerts
        status_txt = "روشن 🔔" if state.instant_trade_alerts else "خاموش 🔕"
        await _reply_or_edit(
            tg,
            ctx,
            f"وضعیت ارسال پیام‌های لحظه‌ای تک‌معامله به <b>{status_txt}</b> تغییر یافت.",
            keyboards.live_menu_kb(state.instant_trade_alerts),
            edit=True,
        )

    # --- Menu 3: Exports & Reports ---
    @router.on_callback("nav:export")
    async def cb_nav_export(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        body = (
            "📁 <b>بخش ۳: خروجی و گزارش‌های تحلیلی</b>\n\n"
            f"فرمت انتخابی فعلی: <code>{esc(state.export_format.upper())}</code>\n"
            "می‌توانید خروجی فوری معاملات زنده یا بازه زمانی دلخواه را دریافت کنید:"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.export_menu_kb(state.export_format), edit=True)

    @router.on_callback("ex:fmt_menu")
    async def cb_ex_fmt_menu(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        await _reply_or_edit(
            tg,
            ctx,
            "📄 <b>انتخاب فرمت خروجی گزارش‌ها:</b>",
            keyboards.export_format_kb(state.export_format),
            edit=True,
        )

    @router.on_callback("ex:set_fmt:", prefix=True)
    async def cb_ex_set_fmt(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        fmt = data.split(":")[-1]
        if fmt not in {"csv", "json", "text"}:
            fmt = "csv"
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.export_format = fmt
        await _reply_or_edit(
            tg,
            ctx,
            f"✅ فرمت خروجی روی <b>{esc(fmt.upper())}</b> تنظیم شد.",
            keyboards.export_menu_kb(state.export_format),
            edit=True,
        )

    @router.on_callback("ex:live")
    async def cb_ex_live(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        trades = await reporter.fetch_trades(session, limit=100)
        snap = await reporter.compute_performance(session)
        caption, payload_bytes, filename = reporter.build_export_payload(
            trades, snap, state.export_format, label="معاملات زنده جلسه جاری"
        )
        if payload_bytes is None:
            await _reply_or_edit(tg, ctx, caption, keyboards.export_menu_kb(state.export_format), edit=True)
        else:
            await tg.send_document(
                ctx.chat_id,
                filename,
                payload_bytes,
                caption=caption,
                reply_markup=keyboards.export_menu_kb(state.export_format),
            )

    @router.on_callback("ex:range_menu")
    async def cb_ex_range_menu(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        del session
        await _reply_or_edit(
            tg,
            ctx,
            "🕒 <b>بازه زمانی مورد نظر برای دریافت خروجی معاملات را انتخاب کنید:</b>",
            keyboards.export_range_kb(),
            edit=True,
        )

    @router.on_callback("ex:preset:", prefix=True)
    async def cb_ex_preset(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        preset = data.split(":")[-1]
        now = datetime.now(UTC)
        if preset == "1h":
            since, label = now - timedelta(hours=1), "۱ ساعت اخیر"
        elif preset == "24h":
            since, label = now - timedelta(hours=24), "۲۴ ساعت اخیر"
        elif preset == "today":
            since = now.replace(hour=0, minute=0, second=0, microsecond=0)
            label = "امروز (UTC)"
        else:
            since, label = now - timedelta(days=7), "۷ روز اخیر"

        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        trades = await reporter.fetch_trades(session, since=since, until=now, limit=2000)
        snap = await reporter.compute_performance(session)
        caption, payload_bytes, filename = reporter.build_export_payload(
            trades, snap, state.export_format, label=label
        )
        if payload_bytes is None:
            await _reply_or_edit(tg, ctx, caption, keyboards.export_menu_kb(state.export_format), edit=True)
        else:
            await tg.send_document(
                ctx.chat_id,
                filename,
                payload_bytes,
                caption=caption,
                reply_markup=keyboards.export_menu_kb(state.export_format),
            )

    @router.on_callback("ex:custom_prompt")
    async def cb_ex_custom_prompt(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.awaiting_input = "export_custom_range"
        state.pending_payload = {}
        body = (
            "✍️ <b>بازه زمانی دستی (UTC)</b>\n\n"
            "لطفاً تاریخ و ساعت شروع و پایان را در قالب زیر ارسال کنید:\n"
            "<code>2026-12-01 00:00 .. 2026-12-08 23:59</code>"
        )
        await _reply_or_edit(
            tg,
            ctx,
            body,
            keyboards.kb(
                [
                    [("❌ انصراف", "input:cancel")],
                    [("⬅️ بازگشت به خروجی‌ها", "nav:export")],
                ]
            ),
            edit=True,
        )

    @router.on_callback("ex:rejects")
    async def cb_ex_rejects(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        report_html = await reporter.render_rejections_report(session, display_tz=state.display_tz)
        await _reply_or_edit(tg, ctx, report_html, keyboards.export_menu_kb(state.export_format), edit=True)

    # --- Menu 4: Profitability & Plan Control (Two-Step Confirmed) ---
    @router.on_callback("nav:perf")
    async def cb_nav_perf(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        await _clear_input_mode(session, ctx.chat_id)
        snap = await reporter.compute_performance(session)
        body = reporter.render_performance_summary(snap)
        await _reply_or_edit(tg, ctx, body, keyboards.perf_menu_kb(), edit=True)

    @router.on_callback("pf:summary")
    async def cb_pf_summary(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        snap = await reporter.compute_performance(session)
        body = reporter.render_performance_summary(snap)
        await _reply_or_edit(tg, ctx, body, keyboards.perf_menu_kb(), edit=True)

    @router.on_callback("pf:breakdown")
    async def cb_pf_breakdown(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        snap = await reporter.compute_performance(session)
        body = reporter.render_performance_breakdown(snap)
        await _reply_or_edit(tg, ctx, body, keyboards.perf_menu_kb(), edit=True)

    @router.on_callback("pf:plans")
    async def cb_pf_plans(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        text_html, plans = await reporter.render_plans_status(session, display_tz=state.display_tz)
        await _reply_or_edit(tg, ctx, text_html, keyboards.plans_control_kb(plans), edit=True)

    @router.on_callback("pf:control")
    async def cb_pf_control(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        text_html, plans = await reporter.render_plans_status(session, display_tz=state.display_tz)
        header = (
            "🛡 <b>کنترل ایمن پلن‌ها (نیازمند تأیید دو مرحله‌ای)</b>\n"
            "هر تغییر وضعیت با قفل اتمیک پایگاه‌داده و ثبت در AuditLog انجام می‌شود.\n\n"
        )
        await _reply_or_edit(tg, ctx, header + text_html, keyboards.plans_control_kb(plans), edit=True)

    @router.on_callback("pl:perf:", prefix=True)
    async def cb_pl_perf(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        raw_id = data[len("pl:perf:") :]
        try:
            plan_uuid = uuid.UUID(raw_id)
        except ValueError:
            await _reply_or_edit(tg, ctx, "شناسه پلن نامعتبر است.", keyboards.perf_menu_kb())
            return
        plan = await session.get(PaperPlan, plan_uuid)
        if plan is None:
            await _reply_or_edit(tg, ctx, "پلن مورد نظر یافت نشد.", keyboards.perf_menu_kb())
            return
        snap = await reporter.compute_performance(session, plan_id=plan.id)
        body = reporter.render_performance_summary(snap, title=f"📊 <b>عملکرد پلن: {esc(plan.name)}</b>")
        await _reply_or_edit(tg, ctx, body, keyboards.plans_control_kb([plan]), edit=True)

    @router.on_callback("pl:ask:", prefix=True)
    async def cb_pl_ask(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        # Format: pl:ask:{run|pause|stop}:{plan_uuid}
        parts = data.split(":", 3)
        if len(parts) != 4:
            return
        _, _, action, raw_id = parts
        try:
            plan_uuid = uuid.UUID(raw_id)
        except ValueError:
            return
        plan = await session.get(PaperPlan, plan_uuid)
        if plan is None:
            await _reply_or_edit(tg, ctx, "پلن یافت نشد.", keyboards.perf_menu_kb())
            return

        action_fa = {
            "run": "شروع / ادامه اجرا (running)",
            "pause": "توقف موقت (paused)",
            "stop": "توقف کامل و دائمی (stopped)",
        }.get(action, esc(action))

        body = (
            "⚠️ <b>تأیید تغییر وضعیت PaperPlan</b>\n\n"
            f"پلن: <b>{esc(plan.name)}</b> (<code>{plan.id}</code>)\n"
            f"وضعیت فعلی: {plan_status_label(plan.status)}\n"
            f"عملیات درخواستی: <b>{action_fa}</b>\n\n"
            "آیا از اعمال این تغییر در پایگاه‌داده اطمینان دارید؟"
        )
        await _reply_or_edit(
            tg,
            ctx,
            body,
            keyboards.confirm_plan_action_kb(action, str(plan.id)),
            edit=True,
        )

    @router.on_callback("pl:do:", prefix=True)
    async def cb_pl_do(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        # Format: pl:do:{run|pause|stop}:{plan_uuid}
        parts = data.split(":", 3)
        if len(parts) != 4:
            return
        _, _, action, raw_id = parts
        target_status = {
            "run": PlanStatus.RUNNING.value,
            "pause": PlanStatus.PAUSED.value,
            "stop": PlanStatus.STOPPED.value,
        }.get(action)
        if target_status is None:
            return
        try:
            plan_uuid = uuid.UUID(raw_id)
        except ValueError:
            return

        # Rule 21: Atomic row-locked transition in PostgreSQL
        plan = await session.get(PaperPlan, plan_uuid, with_for_update=True)
        if plan is None:
            await _reply_or_edit(tg, ctx, "پلن یافت نشد.", keyboards.perf_menu_kb())
            return

        allowed = PLAN_TRANSITIONS.get(plan.status, set())
        if target_status not in allowed:
            await _reply_or_edit(
                tg,
                ctx,
                f"⛔ تغییر وضعیت از <code>{esc(plan.status)}</code> به "
                f"<code>{esc(target_status)}</code> مجاز نیست.",
                keyboards.plans_control_kb([plan]),
                edit=True,
            )
            return

        previous = plan.status
        plan.status = target_status
        reason_note = f"telegram_confirmed_{action}_by_{ctx.user_id}"
        plan.halt_reason = reason_note if target_status == PlanStatus.STOPPED.value else None

        session.add(
            AuditLog(
                user_id=plan.user_id,
                action="paper_plan.status.telegram",
                target_type="paper_plan",
                target_id=str(plan.id),
                outcome=plan.status,
                detail={
                    "from": previous,
                    "to": plan.status,
                    "telegram_admin_id": ctx.user_id,
                    "reason": reason_note,
                },
            )
        )
        await session.flush()

        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        text_html, plans = await reporter.render_plans_status(session, display_tz=state.display_tz)
        msg = (
            f"✅ وضعیت پلن <b>{esc(plan.name)}</b> به‌صورت اتمیک به "
            f"<b>{plan_status_label(plan.status)}</b> تغییر یافت.\n\n{text_html}"
        )
        await _reply_or_edit(tg, ctx, msg, keyboards.plans_control_kb(plans), edit=True)

    @router.on_callback("pl:cancel")
    async def cb_pl_cancel(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        text_html, plans = await reporter.render_plans_status(session, display_tz=state.display_tz)
        await _reply_or_edit(
            tg,
            ctx,
            f"❌ عملیات تغییر وضعیت لغو شد و هیچ تغییری اعمال نگردید.\n\n{text_html}",
            keyboards.plans_control_kb(plans),
            edit=True,
        )

    # --- Alert Quick Actions ---
    @router.on_callback("al:detail:", prefix=True)
    async def cb_al_detail(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        raw_id = data[len("al:detail:") :]
        try:
            alert_uuid = uuid.UUID(raw_id)
        except ValueError:
            return
        alert = await session.get(SentAlert, alert_uuid)
        if alert is None:
            return
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        detail_html = (
            f"{alert.text_body}\n\n"
            f"🔑 کلید یکتا: <code>{esc(alert.dedupe_key)}</code>\n"
            f"🕒 زمان ثبت: <code>{fmt_ts(alert.created_at, tz_mode=state.display_tz)}</code>"
        )
        await _reply_or_edit(tg, ctx, detail_html, keyboards.settings_menu_kb("always"), edit=True)

    @router.on_callback("al:ack:", prefix=True)
    async def cb_al_ack(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        raw_id = data[len("al:ack:") :]
        try:
            alert_uuid = uuid.UUID(raw_id)
        except ValueError:
            return
        alert = await session.get(SentAlert, alert_uuid)
        if alert is not None:
            alert.acknowledged_at = datetime.now(UTC)
            await session.flush()
        await _reply_or_edit(
            tg,
            ctx,
            "🔕 این هشدار مشاهده و بایگانی شد.",
            keyboards.main_menu_kb(),
            edit=True,
        )

    # --- Menu 5: Settings, Critical Alerts & Health ---
    @router.on_callback("nav:settings")
    async def cb_nav_settings(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        mode_fa = (
            "ارسال در تمام چرخه‌ها (حتی بدون سیگنال، فشرده)"
            if state.report_5m_mode == "always"
            else "ارسال فقط هنگام شکل‌گیری سیگنال یا خطا"
        )
        body = (
            "⚙️ <b>بخش ۵: تنظیمات، هشدارها و سلامت سرویس</b>\n\n"
            f"• حالت گزارش ۵ دقیقه‌ای: <b>{mode_fa}</b>\n"
            f"• نمایش تاریخ/ساعت: <b>{display_tz_label(state.display_tz)}</b>\n"
            f"• فرمت خروجی پیش‌فرض: <code>{esc(state.export_format.upper())}</code>"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.settings_menu_kb(state.report_5m_mode), edit=True)

    @router.on_callback("tz:menu")
    async def cb_tz_menu(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        body = (
            "🕐 <b>تنظیم تاریخ / منطقه زمانی نمایش</b>\n\n"
            "این تنظیم فقط روی <b>نمایش</b> تاریخ/ساعت در پیام‌ها و گزارش‌های ربات اثر دارد؛ "
            "زمان داخلی موتور، پایگاه‌داده و کندل‌ها همچنان <b>UTC</b> می‌ماند.\n\n"
            f"حالت فعلی: <b>{display_tz_label(state.display_tz)}</b>"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.settings_datetime_kb(state.display_tz), edit=True)

    @router.on_callback("tz:set:", prefix=True)
    async def cb_tz_set(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, data: str) -> None:
        mode = data[len("tz:set:") :]
        if mode not in DISPLAY_TZ_MODES:
            return
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.display_tz = mode
        # Force the live window to re-render under the new display mode on the
        # next refresh (its digest-skip would otherwise keep the old format).
        state.last_rendered_hash = None
        await session.flush()
        await _reply_or_edit(
            tg,
            ctx,
            f"✅ نمایش تاریخ/ساعت به <b>{display_tz_label(mode)}</b> تغییر یافت.\n"
            "زمان داخلی موتور، پایگاه‌داده و کندل‌ها بدون تغییر همچنان UTC است.",
            keyboards.settings_datetime_kb(mode),
            edit=True,
        )

    @router.on_callback("st:toggle_5m")
    async def cb_st_toggle_5m(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.report_5m_mode = "signals_only" if state.report_5m_mode == "always" else "always"
        mode_fa = "همیشه هر ۵ دقیقه" if state.report_5m_mode == "always" else "فقط هنگام وجود سیگنال"
        await _reply_or_edit(
            tg,
            ctx,
            f"✅ حالت گزارش ۵ دقیقه‌ای به <b>{mode_fa}</b> تغییر یافت.",
            keyboards.settings_menu_kb(state.report_5m_mode),
            edit=True,
        )

    # =========================================================================
    # PERIODIC-REPORT SETTINGS SUBMENU (st:report*)
    # REPORT-ONLY: schedules/shapes Telegram reports. Never touches the
    # trading cycle, candle ingestion, guards or PAPER execution, and never
    # changes internal/DB time (loop start is a UTC anchor rendered per the
    # chat's display preference). Schedule-affecting changes re-anchor
    # `last_5m_slot` (None) so no burst of reports is ever sent.
    # =========================================================================
    @router.on_callback("st:report")
    async def cb_st_report(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        await _reply_or_edit(
            tg, ctx, _report_settings_body(state), keyboards.settings_report_kb(state), edit=True
        )

    @router.on_callback("st:report:mode")
    async def cb_st_report_mode(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.report_5m_mode = "signals_only" if state.report_5m_mode == "always" else "always"
        await _reply_or_edit(
            tg, ctx, _report_settings_body(state), keyboards.settings_report_kb(state), edit=True
        )

    @router.on_callback("st:report:pause")
    async def cb_st_report_pause(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.report_paused = not state.report_paused
        if not state.report_paused:
            # Resuming re-anchors the schedule: the first report lands on the
            # next boundary instead of replaying everything missed while paused.
            state.last_5m_slot = None
        await _reply_or_edit(
            tg, ctx, _report_settings_body(state), keyboards.settings_report_kb(state), edit=True
        )

    @router.on_callback("st:report:interval")
    async def cb_st_report_interval(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        state.awaiting_input = "report_interval"
        state.pending_payload = {}
        await _reply_or_edit(tg, ctx, _REPORT_INTERVAL_PROMPT, _report_input_kb(), edit=True)

    @router.on_callback("st:report:start")
    async def cb_st_report_start(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        state.awaiting_input = "report_start_time"
        state.pending_payload = {}
        await _reply_or_edit(tg, ctx, _REPORT_START_PROMPT, _report_input_kb(), edit=True)

    @router.on_callback("st:report:content:", prefix=True)
    async def cb_st_report_content(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        data: str,
    ) -> None:
        content = data.removeprefix("st:report:content:")
        if content not in REPORT_CONTENT_MODES:
            return
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.report_content = content
        # Content switch only changes what a due slot renders; the schedule
        # grid stays put (no last_5m_slot reset) so timing is unaffected.
        await _reply_or_edit(
            tg, ctx, _report_settings_body(state), keyboards.settings_report_kb(state), edit=True
        )

    @router.on_callback("st:report:reset")
    async def cb_st_report_reset(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        _data: str,
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        state.report_5m_mode = "always"
        state.report_interval_minutes = 5
        state.report_start_time = "00:00"
        state.report_content = "all_signals"
        state.report_paused = False
        state.last_5m_slot = None  # re-anchor after a schedule reset
        body = "♻️ تنظیمات گزارش به پیش‌فرض بازنشانی شد.\n\n" + _report_settings_body(state)
        await _reply_or_edit(tg, ctx, body, keyboards.settings_report_kb(state), edit=True)

    @router.on_callback("st:alerts")
    async def cb_st_alerts(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        crit_rows = list(
            (
                await session.execute(
                    select(SentAlert)
                    .where(
                        SentAlert.chat_id == ctx.chat_id,
                        SentAlert.category == "critical",
                        SentAlert.acknowledged_at.is_(None),
                    )
                    .order_by(SentAlert.created_at.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )
        if not crit_rows:
            body = "🚨 <b>وضعیت هشدارهای بحرانی</b>\n\n✅ هیچ هشدار بحرانی فعالی وجود ندارد."
        else:
            lines = [f"🚨 <b>هشدارهای بحرانی فعال ({len(crit_rows)} مورد):</b>\n"]
            for a in crit_rows[:5]:
                lines.append(
                    f"• <code>{fmt_ts(a.created_at, tz_mode=state.display_tz)}</code> — "
                    f"<code>{esc(a.dedupe_key)}</code>"
                )
            body = "\n".join(lines)
        await _reply_or_edit(tg, ctx, body, keyboards.settings_menu_kb(state.report_5m_mode), edit=True)

    @router.on_callback("st:health")
    async def cb_st_health(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        db_ok = bool((await session.execute(text("SELECT 1"))).scalar_one() == 1)
        pending_cnt = (
            await session.execute(
                select(func.count()).select_from(SentAlert).where(SentAlert.status == "pending")
            )
        ).scalar_one()
        sent_cnt = (
            await session.execute(
                select(func.count()).select_from(SentAlert).where(SentAlert.status == "sent")
            )
        ).scalar_one()

        err_txt = (
            f"<code>{esc(redact_secrets(state.last_error_summary))}</code> "
            f"({fmt_ts(state.last_error_at, tz_mode=state.display_tz)})"
            if state.last_error_summary
            else "بدون خطا ✅"
        )
        body = (
            "🩺 <b>وضعیت سلامت اتصال و ایمنی سامانه</b>\n\n"
            f"• نسخه هسته CTS: <code>{esc(API_VERSION)}</code>\n"
            f"• اتصال پایگاه‌داده PostgreSQL: {'برقرار ✅' if db_ok else 'قطع ❌'}\n"
            f"• معامله واقعی صرافی (LIVE_TRADING_SUPPORTED): "
            f"<code>{esc(str(LIVE_TRADING_SUPPORTED))}</code> 🔒\n"
            f"• پیام‌های ارسال‌شده یکتا: <code>{sent_cnt}</code> | در صف ارسال: <code>{pending_cnt}</code>\n"
            f"• آخرین خطای ثبت‌شده: {err_txt}"
        )
        await _reply_or_edit(tg, ctx, body, keyboards.settings_menu_kb(state.report_5m_mode), edit=True)

    # --- PAPER Wallet Reset (owner-confirmed, two-step) ---
    @router.on_callback("wal:ask")
    async def cb_wal_ask(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        state.awaiting_input = "wallet_reset_amount"
        state.pending_payload = {}
        snap = await reporter.compute_performance(session)
        body = (
            "🔄 <b>ریست کیف پول آزمایشی (PAPER)</b>\n\n"
            f"• وضعیت فعلی: سرمایه کل <code>{fmt_decimal(snap.current_equity)}</code> "
            f"{esc(snap.quote_asset)} | موجودی پایه: <code>{fmt_decimal(snap.initial_balance)}</code>\n\n"
            "پس از <b>تأیید شما</b> انجام می‌شود:\n"
            "• پاک‌سازی کامل سفارش‌ها، معاملات و تاریخچه عملکرد\n"
            "• شارژ کیف پول با مبلغ پایه جدید\n"
            "• پلن‌های فعال حفظ می‌شوند و با کیف پول جدید ادامه می‌دهند\n\n"
            "مبلغ پایه جدید به دلار را وارد کنید (مثال: <code>50</code>):"
        )
        await _reply_or_edit(
            tg,
            ctx,
            body,
            keyboards.kb(
                [
                    [("❌ انصراف", "input:cancel")],
                    [("⬅️ بازگشت به تنظیمات", "nav:settings")],
                ]
            ),
            edit=True,
        )

    @router.on_callback("wal:do")
    async def cb_wal_do(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        amount = _parse_wallet_amount(str(state.pending_payload.get("amount", "")))
        if amount is None:
            state.awaiting_input = "wallet_reset_amount"
            state.pending_payload = {}
            await _reply_or_edit(
                tg,
                ctx,
                "⚠️ مبلغ تأییدشده یافت نشد؛ لطفاً دوباره مبلغ پایه جدید را وارد کنید (مثال: <code>50</code>):",
                keyboards.kb([[("❌ انصراف", "input:cancel")]]),
                edit=True,
            )
            return

        account = await paper_service.resolve_primary_paper_account(session)
        try:
            stats = await paper_service.reset_paper_wallet(
                session,
                new_balance=amount,
                admin_telegram_id=ctx.user_id,
                account=account,
            )
        except LookupError:
            state.awaiting_input = None
            state.pending_payload = {}
            await _reply_or_edit(
                tg,
                ctx,
                "⚠️ حساب کاربری مالک یافت نشد؛ ابتدا دستور <code>make seed</code> را اجرا کنید "
                "تا حساب ساخته شود، سپس دوباره تلاش کنید.",
                keyboards.settings_menu_kb(state.report_5m_mode),
                edit=True,
            )
            return

        state.awaiting_input = None
        state.pending_payload = {}
        acc = stats["account"]
        if stats["created"]:
            body = (
                "✅ <b>کیف پول آزمایشی جدید ساخته شد</b>\n\n"
                f"🏦 حساب: <code>{esc(acc.name)}</code>\n"
                f"💵 موجودی پایه: <code>{fmt_decimal(amount)}</code> {esc(acc.quote_asset)}\n"
                "📝 ثبت در AuditLog: <code>wallet.create.telegram</code>"
            )
        else:
            body = (
                "✅ <b>کیف پول آزمایشی ریست شد</b>\n\n"
                f"🏦 حساب: <code>{esc(acc.name)}</code>\n"
                f"💵 موجودی پایه: <code>{fmt_decimal(amount)}</code> {esc(acc.quote_asset)} "
                f"(قبل: <code>{fmt_decimal(stats['old_balance'])}</code>)\n"
                f"🗑 پاک‌سازی: <code>{stats['orders_deleted']}</code> سفارش، "
                f"<code>{stats['fills_deleted']}</code> معامله، "
                f"<code>{stats['decisions_deleted']}</code> رکورد تصمیم، "
                f"<code>{stats['marks_deleted']}</code> نشانگر equity، "
                f"<code>{stats['cycles_deleted']}</code> چرخه پلن\n"
                "📋 پلن‌های فعال بدون تغییر ادامه می‌یابند.\n"
                "📝 ثبت در AuditLog: <code>wallet.reset.telegram</code>"
            )
        await _reply_or_edit(tg, ctx, body, keyboards.settings_menu_kb(state.report_5m_mode), edit=True)

    @router.on_callback("wal:cancel")
    async def cb_wal_cancel(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        state = await _clear_input_mode(session, ctx.chat_id)
        await _reply_or_edit(
            tg,
            ctx,
            "❌ عملیات ریست لغو شد و هیچ تغییری اعمال نگردید.",
            keyboards.settings_menu_kb(state.report_5m_mode),
            edit=True,
        )

    @router.on_callback("input:cancel")
    async def cb_input_cancel(
        session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _data: str
    ) -> None:
        await _send_main_menu(session, tg, ctx, edit=True)

    # =========================================================================
    # 3. SLASH COMMAND HANDLERS (/start, /menu, /summary, /live, /watchlist, /health)
    # =========================================================================
    @router.on_command("start")
    async def cmd_start(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        await watchlist.ensure_default_watchlist(session)
        await _send_main_menu(session, tg, ctx, edit=False)

    @router.on_command("menu")
    async def cmd_menu(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        await _send_main_menu(session, tg, ctx, edit=False)

    @router.on_command("summary")
    async def cmd_summary(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        snap = await reporter.compute_performance(session)
        body = reporter.render_performance_summary(snap)
        await tg.send_message(ctx.chat_id, body, reply_markup=keyboards.perf_menu_kb())

    @router.on_command("live")
    async def cmd_live(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        now = datetime.now(UTC)
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        rendered = await reporter.render_live_window(session, now=now, display_tz=state.display_tz)
        res = await tg.send_message(ctx.chat_id, rendered, reply_markup=keyboards.live_window_inline_kb())
        stable_lines = [ln for ln in rendered.splitlines() if not ln.startswith("🕒 آخرین بروزرسانی:")]
        state.live_message_id = res.message_id
        state.live_window_active = True
        state.last_rendered_hash = hashlib.sha256("\n".join(stable_lines).encode("utf-8")).hexdigest()
        state.last_refreshed_at = now

    @router.on_command("watchlist")
    async def cmd_watchlist(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        rows, has_sig = await reporter.scan_watchlist(session)
        report_html = reporter.render_5m_scan_report(
            rows, has_sig, compact_when_idle=False, display_tz=state.display_tz
        )
        await tg.send_message(ctx.chat_id, report_html, reply_markup=keyboards.watch_menu_kb())

    @router.on_command("health")
    async def cmd_health(session: AsyncSession, tg: TelegramClient, ctx: UpdateContext, _arg: str) -> None:
        await cb_st_health(session, tg, ctx, "st:health")

    # =========================================================================
    # 4. FREE-TEXT INPUT HANDLER (Watchlist Add by Name & Custom Export Range)
    # =========================================================================
    @router.on_text
    async def handle_free_text(
        session: AsyncSession,
        tg: TelegramClient,
        ctx: UpdateContext,
        text_in: str,
    ) -> None:
        state = await monitor.ensure_chat_state(session, ctx.chat_id)
        mode = state.awaiting_input

        if mode == "watchlist_add":
            res = await watchlist.resolve_symbol_input(session, text_in)
            if res.matched_symbol and res.supported_in_market:
                item = await watchlist.add_or_activate_symbol(session, res.matched_symbol)
                state.awaiting_input = None
                state.pending_payload = {}
                await tg.send_message(
                    ctx.chat_id,
                    f"✅ ارز <b>{esc(item.symbol)}</b> شناسایی شد و در دیده‌بان <b>فعال</b> گردید.",
                    reply_markup=keyboards.watch_menu_kb(),
                )
                return

            if res.suggestions:
                await tg.send_message(
                    ctx.chat_id,
                    f"🔎 عبارت <code>{esc(text_in)}</code> دقیق نبود؛ آیا منظور شما یکی از گزینه‌های زیر است؟",
                    reply_markup=keyboards.suggestions_kb(res.suggestions),
                )
                return

            await tg.send_message(
                ctx.chat_id,
                f"⚠️ نماد یا ارز <code>{esc(text_in)}</code> در بازار پشتیبانی‌شده یافت نشد.\n"
                "لطفاً نام دیگری وارد کنید یا از فهرست ۲۰ ارز مبنا انتخاب نمایید.",
                reply_markup=keyboards.kb(
                    [[("📋 فهرست ۲۰ ارز مبنا", "wl:base20:0"), ("❌ انصراف", "input:cancel")]]
                ),
            )
            return

        if mode == "export_custom_range":
            parsed = _parse_custom_range(text_in)
            if parsed is None:
                await tg.send_message(
                    ctx.chat_id,
                    "⚠️ فرمت بازه زمانی معتبر نیست.\n"
                    "نمونه صحیح:\n<code>2026-12-01 00:00 .. 2026-12-08 23:59</code>",
                    reply_markup=keyboards.kb([[("❌ انصراف", "input:cancel")]]),
                )
                return

            since, until = parsed
            state.awaiting_input = None
            state.pending_payload = {}
            trades = await reporter.fetch_trades(session, since=since, until=until, limit=5000)
            snap = await reporter.compute_performance(session)
            label = f"{fmt_ts(since)} تا {fmt_ts(until)}"
            caption, payload_bytes, filename = reporter.build_export_payload(
                trades, snap, state.export_format, label=label
            )
            if payload_bytes is None:
                await tg.send_message(
                    ctx.chat_id,
                    caption,
                    reply_markup=keyboards.export_menu_kb(state.export_format),
                )
            else:
                await tg.send_document(
                    ctx.chat_id,
                    filename,
                    payload_bytes,
                    caption=caption,
                    reply_markup=keyboards.export_menu_kb(state.export_format),
                )
            return

        if mode == "wallet_reset_amount":
            amount = _parse_wallet_amount(text_in)
            if amount is None:
                await tg.send_message(
                    ctx.chat_id,
                    "⚠️ مبلغ نامعتبر است. یک عدد مثبت وارد کنید "
                    "(مثال: <code>50</code> یا <code>1250.5</code>):",
                    reply_markup=keyboards.kb([[("❌ انصراف", "input:cancel")]]),
                )
                return
            state.awaiting_input = None
            state.pending_payload = {"amount": str(amount)}
            confirm = (
                "⚠️ <b>تأیید نهایی ریست کیف پول</b>\n\n"
                f"💵 مبلغ پایه جدید: <code>{fmt_decimal(amount)}</code> USDT\n"
                "عملیات: پاک‌سازی کامل معاملات و تاریخچه + شارژ مجدد کیف پول.\n"
                "پلن‌های فعال حفظ می‌شوند. این عملیات قابل بازگشت نیست."
            )
            await tg.send_message(
                ctx.chat_id,
                confirm,
                reply_markup=keyboards.wallet_reset_confirm_kb(),
            )
            return

        if mode == "report_interval":
            minutes = parse_report_interval(text_in)
            if minutes is None:
                # Invalid input: show a clear error and STAY in the same
                # awaiting state so the owner can simply retype.
                await tg.send_message(
                    ctx.chat_id,
                    "⚠️ بازه نامعتبر است: یک عدد صحیح بین <code>۱</code> تا <code>۱۰۰۸۰</code> "
                    "وارد کنید (مثال: <code>5</code>، <code>60</code>، <code>1440</code> یا "
                    "<code>3600</code>).",
                    reply_markup=_report_input_kb(),
                )
                return
            state.report_interval_minutes = minutes
            state.last_5m_slot = None  # schedule change: re-anchor, never a burst
            state.awaiting_input = None
            state.pending_payload = {}
            await tg.send_message(
                ctx.chat_id,
                f"✅ بازهٔ ارسال گزارش تنظیم شد: <b>{fmt_interval_fa(minutes)}</b> "
                f"(<code>{minutes}</code> دقیقه).\n"
                "گزارش بعدی از مرز تازهٔ همین بازه ارسال می‌شود.",
                reply_markup=keyboards.settings_report_kb(state),
            )
            return

        if mode == "report_start_time":
            start = parse_report_start(text_in)
            if start is None:
                await tg.send_message(
                    ctx.chat_id,
                    "⚠️ ساعت نامعتبر است: قالب <code>HH:MM</code> در بازهٔ <code>00:00</code> تا "
                    "<code>23:59</code> (مثال: <code>16:55</code> یا <code>09:00</code>) یا فقط "
                    "ساعت (مثال: <code>16</code> ← 16:00 و <code>4</code> ← 04:00).",
                    reply_markup=_report_input_kb(),
                )
                return
            state.report_start_time = start
            state.last_5m_slot = None  # schedule change: re-anchor, never a burst
            state.awaiting_input = None
            state.pending_payload = {}
            try:
                hour_s, minute_s = start.split(":")
                start_dt = datetime.now(UTC).replace(
                    hour=int(hour_s), minute=int(minute_s), second=0, microsecond=0
                )
                tehran = start_dt.astimezone(TEHRAN_TZ).strftime("%H:%M")
            except (ValueError, AttributeError):  # pragma: no cover - parser guarantees format
                tehran = ""
            confirm = (
                f"✅ ساعت شروع حلقه تنظیم شد — ساعت انتخاب‌شده: <b>{esc(start)}</b> (به وقت UTC، ۲۴ ساعته)."
            )
            if tehran and state.display_tz in ("tehran", "both"):
                confirm += f"\nمعادل تهران: <b>{esc(tehran)}</b>."
            confirm += "\nگزارش بعدی از مرز تازهٔ همین حلقه ارسال می‌شود."
            await tg.send_message(
                ctx.chat_id,
                confirm,
                reply_markup=keyboards.settings_report_kb(state),
            )
            return

        # Default when not awaiting text: guide user back to inline menu without spam
        await tg.send_message(
            ctx.chat_id,
            "از دکمه‌های منوی زیر برای کنترل و مشاهده گزارش‌ها استفاده کنید:",
            reply_markup=keyboards.main_menu_kb(),
        )

    log.debug(
        "router initialized: exact_cb=%d prefix_cb=%d commands=%s",
        len(router.callback_exact),
        len(router.callback_prefixes),
        json.dumps(sorted(router.command_handlers)),
    )
    return router
